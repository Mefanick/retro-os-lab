#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
snake_memory_eater.py
=====================

Snake clássico em TUI (curses) projetado para rodar em um Linux minimalista
(Buildroot, TTY puro, sem X11). A cada comida ingerida, aloca permanentemente
um bloco grande de RAM e mantém referência global (memory eater / stress test).

Calibrado para máquinas com ~2 GiB de RAM: o vazamento é agressivo o suficiente
para provocar esgotamento de memória em tempo de demonstração.

Uso:
    python3 snake_memory_eater.py

Controles (jogo):
    Setas ou W/A/S/D  -> movimento
    P                  -> pausa
    U                  -> RAM+VM: acima de 10% RAM divide 50/50 (RAM/VM)
                         U OFF: toda VM vai para RAM (materializa)
                         U liga sozinho quando RSS >= 50% do limite
    I                  -> metade da RAM em uso vira VM (libera RSS de verdade)
    [ / ]              -> menos / mais nucleos de CPU (max 4)
    Q                  -> sair

Controles (menu após GAME OVER):
    Setas cima/baixo   -> selecionar opção
    Enter              -> confirmar
    U / I / [ / ]      -> memoria e CPU (leak continua visivel)
    Q                  -> sair
"""

import curses
import gc
import random
import sys
import time
from collections import deque

from labirinto_bfs_burner_vm4 import (
    MAZE_SIZE,
    WALL_DENSITY,
    BurnWorkerPool,
    _pin_main_to_ui_core,
    effective_core_count,
)

from telemetria import (
    SnakeMemoryMonitor,
    layout_right_panel,
    read_meminfo,
    read_proc_status,
    refresh_split_layout,
)

# =============================================================================
# VAZAMENTO DE MEMÓRIA INTENCIONAL (Memory Eater)
# =============================================================================
# 32 MiB por comida: em ~2 GiB de RAM, ~50 comidas levam o processo ao limite.
LEAK_BLOCK_SIZE = 32 * 1024 * 1024
LEAK_BLOCK_MIB = LEAK_BLOCK_SIZE // (1024 * 1024)

# Reserva para kernel/SO em máquina de 2 GiB (ajusta se MemTotal for menor).
OOM_RAM_MARGIN = 0.12
FALLBACK_RAM_KIB = 2 * 1024 * 1024

LEAKED_MEMORY = []
LEAKED_RAM = []       # Blocos com paginas residentes (fase RAM).
LEAKED_VIRTUAL = []   # Blocos reservados em VM sem materializar tudo.

PHASE_RAM = "ram"
PHASE_VIRTUAL = "virtual"
PHASE_HYBRID = "hybrid"

# Com U ativo: abaixo desta fracao do limite de RSS, so RAM; acima, 50/50.
RAM_SPLIT_THRESHOLD = 0.10
# Ativa U automaticamente quando RSS atinge esta fracao do limite.
AUTO_U_RAM_THRESHOLD = 0.50

# Blocos movidos RAM->VM pela tecla I (referencias para reverter exatamente).
LEAKED_I_SWAP = []


class VirtualSlot:
    """Reserva logica de VM sem bytearray: nao consome RSS ate materializar."""

    __slots__ = ("size", "tag")

    def __init__(self, size, tag=0):
        self.size = size
        self.tag = tag

    def __len__(self):
        return self.size


def _entry_size(entry):
    return len(entry)

# =============================================================================
# CONFIGURAÇÃO DO JOGO
# =============================================================================
INITIAL_SNAKE_LENGTH = 3
TICK_SECONDS = 0.12
TURBO_TICK = 0.025
SPEEDUP_EVERY = 5
MIN_TICK = 0.05
MIN_TICK_TURBO = 0.015
CRASH_SCREEN_SECONDS = 4.0    # Tempo da tela "CRASH!" antes de restaurar o terminal.
CRASH_REDRAW_INTERVAL = 0.5 # Atualiza telemetria durante a espera do crash.

MODE_MANUAL = 0
MODE_AUTO = 1
MODE_AUTO_TURBO = 2

MENU_OPTIONS = (
    ("Jogar", MODE_MANUAL),
    ("Robo jogar", MODE_AUTO),
    ("Robo turbo", MODE_AUTO_TURBO),
)

CH_SNAKE_HEAD = "@"
CH_SNAKE_BODY = "o"
CH_FOOD = "*"

DIRS = ((-1, 0), (1, 0), (0, -1), (0, 1))


def system_ram_kib():
    return read_meminfo().get("MemTotal", FALLBACK_RAM_KIB) or FALLBACK_RAM_KIB


def oom_limit_kib():
    return int(system_ram_kib() * (1.0 - OOM_RAM_MARGIN))


def leak_resident_block():
    """Materializa paginas fisicas (RSS) tocando cada pagina de 4 KiB."""
    block = bytearray(LEAK_BLOCK_SIZE)
    for offset in range(0, LEAK_BLOCK_SIZE, 4096):
        block[offset] = random.randint(1, 255)
    LEAKED_RAM.append(block)
    LEAKED_MEMORY.append(block)
    return True


def leak_virtual_block():
    """Reserva VM logica sem alocar paginas fisicas."""
    slot = VirtualSlot(LEAK_BLOCK_SIZE)
    LEAKED_VIRTUAL.append(slot)
    LEAKED_MEMORY.append(slot)
    return True


def virtual_only_kib():
    """Memoria virtual (slots lazy): soma logica dos blocos em LEAKED_VIRTUAL."""
    return sum(_entry_size(b) for b in LEAKED_VIRTUAL) // 1024


def resident_pool_kib():
    """Memoria residente gerenciada pelo jogo (LEAKED_RAM)."""
    return sum(len(b) for b in LEAKED_RAM) // 1024


def _remove_from_memory_list(block):
    try:
        LEAKED_MEMORY.remove(block)
    except ValueError:
        pass


def _replace_in_memory_list(old_block, new_block):
    try:
        LEAKED_MEMORY[LEAKED_MEMORY.index(old_block)] = new_block
    except ValueError:
        LEAKED_MEMORY.append(new_block)


def dematerialize_resident_block(block):
    """RAM -> VM: descarta bytearray residente e guarda slot leve (libera RSS)."""
    if block in LEAKED_RAM:
        LEAKED_RAM.remove(block)
    size = len(block)
    tag = block[0] if size else 0
    _remove_from_memory_list(block)
    del block
    slot = VirtualSlot(size, tag)
    LEAKED_VIRTUAL.append(slot)
    LEAKED_MEMORY.append(slot)
    return slot


def materialize_virtual_block(block):
    """VM -> RAM: aloca bytearray e materializa paginas."""
    if block in LEAKED_VIRTUAL:
        LEAKED_VIRTUAL.remove(block)
    if isinstance(block, VirtualSlot):
        size = block.size
        data = bytearray(size)
        if size:
            data[0] = block.tag
        for offset in range(0, size, 4096):
            data[offset] = random.randint(1, 255)
        _replace_in_memory_list(block, data)
        LEAKED_RAM.append(data)
        return
    size = len(block)
    for offset in range(0, size, 4096):
        block[offset] = random.randint(1, 255)
    LEAKED_RAM.append(block)


def reset_i_swap_state():
    LEAKED_I_SWAP.clear()


def _release_resident_blocks(count):
    """Dematerializa N blocos RAM para liberar RSS (sem rastrear tecla I)."""
    count = min(count, len(LEAKED_RAM))
    for _ in range(count):
        dematerialize_resident_block(LEAKED_RAM.pop())
    if count:
        gc.collect()


def apply_i_toggle(i_swap_active):
    """I ON: metade dos blocos RAM vira VM. I OFF: reverte os mesmos blocos."""
    if i_swap_active:
        while LEAKED_I_SWAP:
            block = LEAKED_I_SWAP.pop()
            if block in LEAKED_VIRTUAL:
                materialize_virtual_block(block)
        gc.collect()
        return False
    if not LEAKED_RAM:
        return False
    n = len(LEAKED_RAM) // 2
    if n < 1:
        n = 1
    n = min(n, len(LEAKED_RAM))
    moved = 0
    for _ in range(n):
        lazy = dematerialize_resident_block(LEAKED_RAM.pop())
        LEAKED_I_SWAP.append(lazy)
        moved += 1
    if moved:
        gc.collect()
    return moved > 0


def leak_half_resident():
    """Metade do bloco materializada em RAM."""
    half = LEAK_BLOCK_SIZE // 2
    block = bytearray(half)
    for offset in range(0, half, 4096):
        block[offset] = random.randint(1, 255)
    LEAKED_RAM.append(block)
    LEAKED_MEMORY.append(block)


def leak_half_virtual():
    """Metade do bloco reservada como slot virtual (sem RSS)."""
    half = LEAK_BLOCK_SIZE // 2
    slot = VirtualSlot(half)
    LEAKED_VIRTUAL.append(slot)
    LEAKED_MEMORY.append(slot)


def leak_split_50_50():
    """Divide o vazamento: 50% RSS + 50% mapa virtual."""
    leak_half_resident()
    leak_half_virtual()
    return True


def ram_fill_ratio():
    """Fracao do limite de RSS ja consumida (0.0 .. 1.0)."""
    lim = effective_rss_limit_kib()
    if lim <= 0:
        return 0.0
    return process_rss_kib() / float(lim)


def materialize_virtual_blocks():
    """Transfere todos os blocos virtuais para RAM."""
    LEAKED_I_SWAP.clear()
    while LEAKED_VIRTUAL:
        materialize_virtual_block(LEAKED_VIRTUAL.pop(0))
    gc.collect()


def maybe_auto_enable_u(u_hybrid_enabled, u_user_disabled):
    """Liga U sozinho quando RSS >= AUTO_U_RAM_THRESHOLD; respeita U OFF manual."""
    ratio = ram_fill_ratio()
    if u_user_disabled:
        if ratio < AUTO_U_RAM_THRESHOLD:
            return u_hybrid_enabled, False
        return u_hybrid_enabled, u_user_disabled
    if not u_hybrid_enabled and ratio >= AUTO_U_RAM_THRESHOLD:
        return True, False
    return u_hybrid_enabled, u_user_disabled


def on_u_auto_activated():
    """Ao ligar U automaticamente, dematerializa metade da RAM gerenciada."""
    if not LEAKED_RAM:
        return
    n = len(LEAKED_RAM) // 2
    if n < 1:
        n = 1
    _release_resident_blocks(n)


def apply_u_toggle(u_hybrid_enabled):
    """U ON: hibrido 10%/50-50. U OFF: toda VM -> RAM."""
    if u_hybrid_enabled:
        materialize_virtual_blocks()
        return False
    return True


def current_memory_phase(u_hybrid_enabled=False):
    """Sem U: so RAM. Com U: RAM ate 10%; depois hibrido 50/50."""
    if not u_hybrid_enabled:
        return PHASE_RAM
    if ram_fill_ratio() < RAM_SPLIT_THRESHOLD:
        return PHASE_RAM
    return PHASE_HYBRID


def leak_memory_adaptive(u_hybrid_enabled=False):
    """Aloca conforme fase. Retorna (ok, fase_usada)."""
    phase = current_memory_phase(u_hybrid_enabled)
    try:
        if phase == PHASE_HYBRID:
            return leak_split_50_50(), phase
        return leak_resident_block(), phase
    except MemoryError:
        return False, phase


def leak_memory_block():
    """Compatibilidade: sempre residente."""
    ok, _ = leak_memory_adaptive(False, False)
    return ok


def total_leaked_mb():
    return sum(_entry_size(b) for b in LEAKED_MEMORY) / (1024 * 1024)


def process_rss_kib():
    return read_proc_status().get("VmRSS", 0)


def process_vmsize_kib():
    return read_proc_status().get("VmSize", 0)


def effective_rss_limit_kib():
    """Limite de RSS antes do crash."""
    return oom_limit_kib()


def effective_vm_limit_kib(u_hybrid_enabled=False):
    """Limite da area virtual (blocos lazy)."""
    return oom_limit_kib()


def block_size_kib():
    return LEAK_BLOCK_SIZE // 1024


def would_exceed_limits(u_hybrid_enabled=False):
    """Verifica limites conforme fase RAM ou hibrida."""
    rss = process_rss_kib()
    blk = block_size_kib()
    half_blk = blk // 2
    rss_lim = effective_rss_limit_kib()
    vm_lim = effective_vm_limit_kib(u_hybrid_enabled)
    phase = current_memory_phase(u_hybrid_enabled)

    if phase == PHASE_HYBRID:
        virt_kib = virtual_only_kib()
        if rss + half_blk >= rss_lim:
            return True, "Limite RAM (modo 50/50)"
        if virt_kib + half_blk >= vm_lim:
            return True, "Limite VM (modo 50/50)"
        return False, ""

    if rss + blk >= rss_lim:
        return True, "Limite RAM"
    return False, ""


def would_exceed_oom_limit():
    return would_exceed_limits(False, False)[0]


def build_crash_info(reason, i_swap_active=False, u_hybrid_enabled=False, memory_phase=PHASE_RAM):
    return {
        "reason": reason,
        "score": 0,
        "leaked_mb": total_leaked_mb(),
        "blocks": len(LEAKED_MEMORY),
        "ram_blocks": len(LEAKED_RAM),
        "virt_blocks": len(LEAKED_VIRTUAL),
        "memory_phase": memory_phase,
        "block_mib": LEAK_BLOCK_MIB,
        "rss_kib": process_rss_kib(),
        "vmsize_kib": process_vmsize_kib(),
        "resident_pool_kib": resident_pool_kib(),
        "virt_pool_kib": virtual_only_kib(),
        "ram_total_kib": system_ram_kib(),
        "oom_limit_kib": effective_rss_limit_kib(),
        "vm_limit_kib": effective_vm_limit_kib(u_hybrid_enabled),
        "i_swap_active": i_swap_active,
        "u_hybrid_enabled": u_hybrid_enabled,
    }


def print_crash_banner(info):
    """Imprime mensagem de crash no terminal (fora do curses)."""
    rss_mib = info["rss_kib"] / 1024.0
    ram_mib = info["ram_total_kib"] / 1024.0
    lines = [
        "",
        "=" * 52,
        "  CRASH: MEMORIA ESGOTADA",
        "=" * 52,
        "  Motivo     : %s" % info["reason"],
        "  Score      : %d" % info["score"],
        "  Vazamento  : %.0f MiB (%d x %d MiB)" % (
            info["leaked_mb"], info["blocks"], info["block_mib"]),
        "  RSS final  : %.1f MiB" % rss_mib,
        "  VM final   : %.1f MiB" % (info.get("vmsize_kib", 0) / 1024.0),
        "  Fase       : %s (%d RAM + %d VM)" % (
            info.get("memory_phase", "?").upper(),
            info.get("ram_blocks", 0),
            info.get("virt_blocks", 0),
        ),
        "  RAM limite : ~%.0f MiB" % (info["oom_limit_kib"] / 1024.0),
        "  VM limite  : ~%.0f MiB%s" % (
            info.get("vm_limit_kib", info["oom_limit_kib"]) / 1024.0,
            " (RAM+VM 50/50, tecla U)" if info.get("u_hybrid_enabled") else "",
        ),
        "  I swap     : %s (%d blocos movidos)" % (
            "ON" if info.get("i_swap_active") else "OFF",
            info.get("virt_blocks", 0),
        ),
        "  RAM total  : %.0f MiB" % ram_mib,
        "=" * 52,
        "",
    ]
    text = "\n".join(lines)
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except OSError:
        pass
    try:
        print(text)
    except OSError:
        pass


def _cell_free(y, x, gh, gw, blocked):
    return 1 <= y < gh - 1 and 1 <= x < gw - 1 and (y, x) not in blocked


def auto_direction(snake, food, gh, gw, current):
    head_y, head_x = snake[0]
    goal_y, goal_x = food
    blocked = set(tuple(seg) for seg in snake[:-1])

    queue = deque()
    visited = {(head_y, head_x)}
    for dy, dx in DIRS:
        ny, nx = head_y + dy, head_x + dx
        if _cell_free(ny, nx, gh, gw, blocked):
            queue.append((ny, nx, dy, dx))
            visited.add((ny, nx))

    while queue:
        y, x, fdy, fdx = queue.popleft()
        if y == goal_y and x == goal_x:
            return (fdy, fdx)
        for dy, dx in DIRS:
            ny, nx = y + dy, x + dx
            if (ny, nx) not in visited and _cell_free(ny, nx, gh, gw, blocked):
                visited.add((ny, nx))
                queue.append((ny, nx, fdy, fdx))

    cdy, cdx = current
    if _cell_free(head_y + cdy, head_x + cdx, gh, gw, blocked):
        return current
    for dy, dx in DIRS:
        if _cell_free(head_y + dy, head_x + dx, gh, gw, blocked):
            return (dy, dx)
    return current


def _mode_label(mode):
    if mode == MODE_AUTO_TURBO:
        return "[TURBO]"
    if mode == MODE_AUTO:
        return "[ROBO]"
    return ""


def _phase_label(phase):
    if phase == PHASE_HYBRID:
        return "50/50"
    return "RAM" if phase == PHASE_RAM else "VIRT"


def _option_line(i_swap_active, u_hybrid_enabled, memory_phase, u_auto_recent=False):
    u = "RAM+VM" if u_hybrid_enabled else "OFF"
    if u_hybrid_enabled and u_auto_recent:
        u = "AUTO"
    i = "RAM->VM" if i_swap_active else "OFF"
    return "F:%s U:%s I:%s" % (_phase_label(memory_phase), u, i)


def _draw(win, snake, food, score, tick, paused=False, play_mode=MODE_MANUAL,
          i_swap_active=False, u_hybrid_enabled=False, memory_phase=PHASE_RAM,
          u_auto_recent=False):
    win.erase()
    win.box()

    color_snake = curses.color_pair(1) if curses.has_colors() else 0
    color_food = curses.color_pair(2) if curses.has_colors() else 0
    color_hud = curses.color_pair(3) if curses.has_colors() else 0

    try:
        win.addch(food[0], food[1], CH_FOOD, color_food)
        for i, (y, x) in enumerate(snake):
            ch = CH_SNAKE_HEAD if i == 0 else CH_SNAKE_BODY
            win.addch(y, x, ch, color_snake)

        gh, gw = win.getmaxyx()
        label = _mode_label(play_mode)
        hud = " S:%d L:%.0f " % (score, total_leaked_mb())
        if label:
            hud = label + hud
        win.addstr(0, 2, hud[: gw - 3], color_hud)
        if gh > 3:
            opt = _option_line(i_swap_active, u_hybrid_enabled, memory_phase, u_auto_recent)
            win.addstr(1, 2, opt[: gw - 3], color_hud)
            detail = "RAM:%d VM:%d" % (len(LEAKED_RAM), len(LEAKED_VIRTUAL))
            win.addstr(2, 2, detail[: gw - 3], color_hud | curses.A_DIM)
            kib = "R:%dK V:%dK" % (resident_pool_kib(), virtual_only_kib())
            if gh > 4:
                win.addstr(3, 2, kib[: gw - 3], color_hud | curses.A_DIM)
        if gh > 2:
            hint = "[/]CPU U/I"
            win.addstr(gh - 1, 2, hint[: gw - 3], color_hud | curses.A_DIM)
        if paused:
            msg = " PAUSADO (P) "
            gh, gw = win.getmaxyx()
            win.addstr(gh // 2, max(1, (gw - len(msg)) // 2), msg, color_hud)
    except curses.error:
        pass


def _draw_game_over_menu(win, score, selected, i_swap_active=False, u_hybrid_enabled=False,
                         memory_phase=PHASE_RAM, u_auto_recent=False):
    win.erase()
    win.box()
    gh, gw = win.getmaxyx()
    color_hud = curses.color_pair(3) if curses.has_colors() else 0
    color_sel = color_hud | curses.A_BOLD

    header = [
        "GAME OVER",
        "Score: %d" % score,
        "Leak : %.0f MiB" % total_leaked_mb(),
        "RAM:%d VM:%d" % (len(LEAKED_RAM), len(LEAKED_VIRTUAL)),
        _option_line(i_swap_active, u_hybrid_enabled, memory_phase, u_auto_recent),
        "",
        "Escolha (setas):",
    ]
    try:
        y = max(1, gh // 2 - (len(header) + len(MENU_OPTIONS)) // 2)
        for line in header:
            x = max(1, (gw - len(line)) // 2)
            win.addstr(y, x, line[: gw - 2], color_hud)
            y += 1
        for i, (label, _) in enumerate(MENU_OPTIONS):
            prefix = "> " if i == selected else "  "
            line = prefix + label
            x = max(1, (gw - len(line)) // 2)
            attr = color_sel if i == selected else color_hud
            win.addstr(y, x, line[: gw - 2], attr)
            y += 1
        footer = "U/I [/] mem+cpu   Enter   Q sair"
        win.addstr(gh - 2, max(1, (gw - len(footer)) // 2), footer[: gw - 2], color_hud)
    except curses.error:
        pass


def _draw_crash_screen(win, reason):
    win.erase()
    win.box()
    gh, gw = win.getmaxyx()
    color_hud = curses.color_pair(3) if curses.has_colors() else 0
    lines = [
        "CRASH!",
        "Memoria esgotada",
        reason[: gw - 4],
        "Leak: %.0f MiB" % total_leaked_mb(),
        "Encerrando...",
    ]
    try:
        for i, ln in enumerate(lines):
            y = gh // 2 - len(lines) // 2 + i
            x = max(1, (gw - len(ln)) // 2)
            win.addstr(y, x, ln, color_hud)
    except curses.error:
        pass


def run_game(stdscr):
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)

    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)

    total_height = curses.LINES
    total_width = curses.COLS
    left_width, _, right_w = layout_right_panel(total_width)

    if left_width < 10 or total_height < 8 or right_w < 20:
        stdscr.nodelay(False)
        stdscr.addstr(0, 0, "Terminal pequeno demais. Aumente a janela e tente de novo.")
        stdscr.addstr(1, 0, "Pressione qualquer tecla para sair...")
        stdscr.getch()
        return None

    telemetry = SnakeMemoryMonitor(color_base=5)
    telemetry.init_colors()
    telemetry_win = stdscr.derwin(total_height, right_w, 0, left_width)
    telemetry.draw(telemetry_win, embedded=True, force=True)

    game_win = stdscr.derwin(total_height, left_width, 0, 0)
    game_win.keypad(True)
    game_win.nodelay(True)

    gh, gw = game_win.getmaxyx()

    def place_food(occupied):
        while True:
            fy = random.randint(1, gh - 2)
            fx = random.randint(1, gw - 2)
            if [fy, fx] not in occupied:
                return [fy, fx]

    snake = [[gh // 2, gw // 2 - i] for i in range(INITIAL_SNAKE_LENGTH)]
    direction = (0, 1)
    food = place_food(snake)
    score = 0
    tick = TICK_SECONDS
    paused = False
    game_over = False
    play_mode = MODE_MANUAL
    menu_selected = 0
    crash_info = None
    i_swap_active = False
    u_hybrid_enabled = False
    u_user_disabled = False
    u_auto_recent = False
    u_auto_until = 0.0
    memory_phase = PHASE_RAM
    last_tick = time.monotonic()

    n_cores = effective_core_count()
    n_workers = n_cores
    cpu_seed = 0
    pending_cpu_jobs = 0
    cpu_change_msg = ""
    cpu_change_until = 0.0
    cpu_pool = BurnWorkerPool(n_cores, n_workers)
    _pin_main_to_ui_core()

    def new_cpu_task():
        nonlocal cpu_seed
        cpu_seed += 1
        return (MAZE_SIZE, WALL_DENSITY, cpu_seed)

    def set_worker_count(count):
        nonlocal n_workers, cpu_change_msg, cpu_change_until
        count = max(1, min(n_cores, count))
        if count == n_workers:
            return
        n_workers = count
        cpu_pool.set_active(n_workers)
        if n_workers < n_cores:
            cpu_change_msg = "CPU 1-%d ativos (%d-%d off)" % (
                n_workers, n_workers + 1, n_cores)
        else:
            cpu_change_msg = "CPU 1-%d todos ativos" % n_cores
        cpu_change_until = time.monotonic() + 1.5

    def pump_cpu_workers():
        nonlocal pending_cpu_jobs
        if paused:
            return
        while pending_cpu_jobs < n_workers * 2:
            if cpu_pool.submit(new_cpu_task()):
                pending_cpu_jobs += 1
            else:
                break
        for _ in cpu_pool.collect():
            pending_cpu_jobs = max(0, pending_cpu_jobs - 1)

    def present():
        nonlocal memory_phase, u_hybrid_enabled, u_user_disabled, u_auto_recent, u_auto_until
        prev_u = u_hybrid_enabled
        u_hybrid_enabled, u_user_disabled = maybe_auto_enable_u(
            u_hybrid_enabled, u_user_disabled)
        if u_hybrid_enabled and not prev_u:
            on_u_auto_activated()
            u_auto_recent = True
            u_auto_until = time.monotonic() + 3.0
        if u_auto_recent and time.monotonic() >= u_auto_until:
            u_auto_recent = False
        memory_phase = current_memory_phase(u_hybrid_enabled)
        pump_cpu_workers()
        msg = cpu_change_msg if time.monotonic() < cpu_change_until else ""
        telemetry.tick(
            telemetry_win,
            embedded=True,
            extra={
                "leaked_mb": total_leaked_mb(),
                "score": score,
                "i_swap_active": i_swap_active,
                "u_hybrid_enabled": u_hybrid_enabled,
                "memory_phase": memory_phase,
                "ram_fill_pct": ram_fill_ratio() * 100.0,
                "ram_blocks": len(LEAKED_RAM),
                "virt_blocks": len(LEAKED_VIRTUAL),
                "virt_only_kib": virtual_only_kib(),
                "resident_pool_kib": resident_pool_kib(),
                "rss_kib": process_rss_kib(),
                "vmsize_kib": process_vmsize_kib(),
                "rss_limit_kib": effective_rss_limit_kib(),
                "vm_limit_kib": effective_vm_limit_kib(u_hybrid_enabled),
                "n_workers": n_workers,
                "n_cores": n_cores,
                "cpu_change_msg": msg,
            },
        )
        refresh_split_layout(stdscr, game_win, telemetry_win, left_width)

    def reset_round(mode):
        nonlocal snake, direction, food, tick, game_over, play_mode, paused
        snake = [[gh // 2, gw // 2 - i] for i in range(INITIAL_SNAKE_LENGTH)]
        direction = (0, 1)
        food = place_food(snake)
        play_mode = mode
        paused = False
        game_over = False
        if mode == MODE_AUTO_TURBO:
            tick = TURBO_TICK
        else:
            tick = TICK_SECONDS

    def trigger_crash(reason):
        nonlocal crash_info
        info = build_crash_info(
            reason, i_swap_active, u_hybrid_enabled, memory_phase)
        info["score"] = score
        crash_info = info
        _draw_crash_screen(game_win, reason)
        present()
        deadline = time.monotonic() + CRASH_SCREEN_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            present()
            time.sleep(min(CRASH_REDRAW_INTERVAL, remaining))

    def apply_key(key, current):
        cdy, cdx = current
        if key in (curses.KEY_UP, ord("w"), ord("W")) and cdy != 1:
            return (-1, 0)
        if key in (curses.KEY_DOWN, ord("s"), ord("S")) and cdy != -1:
            return (1, 0)
        if key in (curses.KEY_LEFT, ord("a"), ord("A")) and cdx != 1:
            return (0, -1)
        if key in (curses.KEY_RIGHT, ord("d"), ord("D")) and cdx != -1:
            return (0, 1)
        return current

    _draw(game_win, snake, food, score, tick, play_mode=play_mode,
          i_swap_active=i_swap_active, u_hybrid_enabled=u_hybrid_enabled,
          memory_phase=memory_phase, u_auto_recent=u_auto_recent)
    present()

    try:
        while crash_info is None:
            key = game_win.getch()
            while key != -1:
                if key in (ord("q"), ord("Q")):
                    return None
                if key == ord("["):
                    set_worker_count(n_workers - 1)
                if key == ord("]"):
                    set_worker_count(n_workers + 1)
                if key in (ord("u"), ord("U")):
                    try:
                        if u_hybrid_enabled:
                            u_hybrid_enabled = apply_u_toggle(True)
                            u_user_disabled = True
                            i_swap_active = False
                        else:
                            u_hybrid_enabled = apply_u_toggle(False)
                            u_user_disabled = False
                            u_auto_recent = False
                    except MemoryError:
                        trigger_crash("MemoryError ao desativar U (VM->RAM)")
                        break
                if key in (ord("i"), ord("I")):
                    try:
                        i_swap_active = apply_i_toggle(i_swap_active)
                    except MemoryError:
                        trigger_crash("MemoryError ao alternar I (RAM<->VM)")
                        break
                if game_over:
                    if key in (curses.KEY_UP, ord("w"), ord("W")):
                        menu_selected = (menu_selected - 1) % len(MENU_OPTIONS)
                    elif key in (curses.KEY_DOWN, ord("s"), ord("S")):
                        menu_selected = (menu_selected + 1) % len(MENU_OPTIONS)
                    elif key in (curses.KEY_ENTER, 10, 13, ord(" ")):
                        reset_round(MENU_OPTIONS[menu_selected][1])
                    key = game_win.getch()
                    continue
                if key in (ord("p"), ord("P")):
                    paused = not paused
                    if paused:
                        cpu_pool.suspend()
                    else:
                        cpu_pool.resume(n_workers)
                if not game_over and play_mode == MODE_MANUAL:
                    direction = apply_key(key, direction)
                key = game_win.getch()

            if game_over:
                _draw_game_over_menu(
                    game_win, score, menu_selected,
                    i_swap_active=i_swap_active, u_hybrid_enabled=u_hybrid_enabled,
                    memory_phase=memory_phase, u_auto_recent=u_auto_recent,
                )
                present()
                time.sleep(0.05)
                continue

            if paused:
                _draw(game_win, snake, food, score, tick, paused=True, play_mode=play_mode,
                      i_swap_active=i_swap_active, u_hybrid_enabled=u_hybrid_enabled,
                      memory_phase=memory_phase, u_auto_recent=u_auto_recent)
                present()
                time.sleep(0.05)
                continue

            now = time.monotonic()
            if now - last_tick < tick:
                time.sleep(0.005)
                continue
            last_tick = now

            if play_mode in (MODE_AUTO, MODE_AUTO_TURBO):
                direction = auto_direction(snake, food, gh, gw, direction)

            head_y, head_x = snake[0]
            dy, dx = direction
            new_head = [head_y + dy, head_x + dx]

            if (new_head[0] <= 0 or new_head[0] >= gh - 1 or
                    new_head[1] <= 0 or new_head[1] >= gw - 1):
                game_over = True
                present()
                continue

            if new_head in snake:
                game_over = True
                present()
                continue

            snake.insert(0, new_head)

            if new_head == food:
                score += 1
                exceeded, reason = would_exceed_limits(u_hybrid_enabled)
                if exceeded:
                    trigger_crash(reason)
                    break
                ok, used_phase = leak_memory_adaptive(u_hybrid_enabled)
                memory_phase = used_phase
                if not ok:
                    trigger_crash("MemoryError: kernel nao concedeu mais RAM/VM")
                    break
                food = place_food(snake)
                min_tick = MIN_TICK_TURBO if play_mode == MODE_AUTO_TURBO else MIN_TICK
                if score % SPEEDUP_EVERY == 0:
                    tick = max(min_tick, tick - 0.01)
            else:
                snake.pop()

            _draw(game_win, snake, food, score, tick, play_mode=play_mode,
                  i_swap_active=i_swap_active, u_hybrid_enabled=u_hybrid_enabled,
                  memory_phase=memory_phase, u_auto_recent=u_auto_recent)
            present()

    finally:
        try:
            cpu_pool.shutdown()
        except Exception:
            pass

    return crash_info


def main():
    crash_info = None
    try:
        crash_info = curses.wrapper(run_game)
    except curses.error:
        crash_info = build_crash_info("Erro fatal no terminal (curses)")
    except MemoryError:
        crash_info = build_crash_info("MemoryError nao tratado no processo principal")

    if crash_info:
        print_crash_banner(crash_info)


if __name__ == "__main__":
    main()
