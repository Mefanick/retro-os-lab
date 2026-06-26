#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
telemetria.py
=============

Monitor de hardware em tempo real (estilo btop) para Linux minimalista
(Buildroot, TTY puro, sem X11). Pode rodar sozinho ou ser importado por
snake_memory_eater.py e labirinto_bfs_burner.py para desenhar na metade
direita do terminal enquanto o jogo ocupa a esquerda.

O Snake usa SnakeMemoryMonitor (RSS + memória virtual do processo).
O labirinto usa TelemetryMonitor (CPU + RAM do sistema).

Uso integrado:
    from telemetria import TelemetryMonitor, layout_right_panel, refresh_split_layout

    left_w, _, right_w = layout_right_panel(curses.COLS)
    game_win = stdscr.derwin(h, left_w, 0, 0)
    tel_win = stdscr.derwin(h, right_w, 0, left_w)
    monitor = TelemetryMonitor(color_base=5)
    monitor.init_colors()
    monitor.draw(tel_win, embedded=True, force=True)
    refresh_split_layout(stdscr, game_win, tel_win, left_w)
"""

import curses
import sys
import time

REFRESH_SECONDS = 0.5

# ASCII puro: compatível com TTY minimalista (Buildroot).
BAR_FULL = "#"
BAR_EMPTY = "-"

# Pares 5..8 por padrão (jogos usam 1..4).
COLOR_BASE = 5


def read_cpu_times():
    result = {}
    try:
        with open("/proc/stat", "r") as fh:
            for line in fh:
                if not line.startswith("cpu"):
                    break
                parts = line.split()
                result[parts[0]] = [int(x) for x in parts[1:]]
    except (OSError, ValueError):
        pass
    return result


def cpu_percent(prev, curr):
    if not prev or not curr:
        return 0.0
    prev_idle = prev[3] + (prev[4] if len(prev) > 4 else 0)
    curr_idle = curr[3] + (curr[4] if len(curr) > 4 else 0)
    delta_total = sum(curr) - sum(prev)
    delta_idle = curr_idle - prev_idle
    if delta_total <= 0:
        return 0.0
    usage = 100.0 * (delta_total - delta_idle) / delta_total
    return max(0.0, min(100.0, usage))


def read_meminfo():
    info = {}
    try:
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                value = rest.strip().split()
                if value:
                    try:
                        info[key] = int(value[0])
                    except ValueError:
                        pass
    except OSError:
        pass
    return info


def read_loadavg():
    try:
        with open("/proc/loadavg", "r") as fh:
            parts = fh.read().split()
            return float(parts[0]), float(parts[1]), float(parts[2])
    except (OSError, ValueError, IndexError):
        return 0.0, 0.0, 0.0


def read_proc_status(pid=None):
    """Lê /proc/<pid>/status e retorna campos de memória do processo (kB)."""
    path = "/proc/self/status" if pid is None else "/proc/%d/status" % pid
    keys = ("VmRSS", "VmSize", "VmSwap", "VmHWM", "VmPeak", "VmData")
    info = {}
    try:
        with open(path, "r") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in keys:
                    parts = rest.strip().split()
                    if parts:
                        try:
                            info[key] = int(parts[0])
                        except ValueError:
                            pass
    except OSError:
        pass
    return info


def mem_used_kib(info):
    total = info.get("MemTotal", 0)
    if "MemAvailable" in info:
        return total - info["MemAvailable"], total
    free = info.get("MemFree", 0)
    buffers = info.get("Buffers", 0)
    cached = info.get("Cached", 0)
    return total - free - buffers - cached, total


def fmt_size(kib):
    value = float(kib)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        if value < 1024:
            return "%6.1f %s" % (value, unit)
        value /= 1024.0
    return "%6.1f PiB" % value


def make_bar(pct, width):
    width = max(1, width)
    filled = int(round((pct / 100.0) * width))
    filled = max(0, min(width, filled))
    return BAR_FULL * filled + BAR_EMPTY * (width - filled)


def layout_right_panel(total_w):
    left_width = total_w // 2
    right_x = left_width
    right_w = total_w - left_width
    return left_width, right_x, right_w


def refresh_split_layout(stdscr, game_win, telemetry_win, split_col):
    """Atualiza jogo + telemetria sem que o refresh da esquerda apague a direita."""
    try:
        for y in range(curses.LINES):
            stdscr.addch(y, split_col, curses.ACS_VLINE)
    except curses.error:
        pass
    game_win.noutrefresh()
    telemetry_win.noutrefresh()
    curses.doupdate()


class TelemetryMonitor:
    """Monitor de hardware para o painel direito (sub-janela dedicada)."""

    def __init__(self, refresh_seconds=REFRESH_SECONDS, color_base=COLOR_BASE):
        self.refresh_seconds = refresh_seconds
        self.color_base = color_base
        self.prev_cpu = {}
        self.last_draw = 0.0
        self._colors_ready = False

    def init_colors(self):
        if not curses.has_colors():
            self._colors_ready = True
            return
        try:
            curses.start_color()
            curses.use_default_colors()
        except curses.error:
            pass
        base = self.color_base
        for idx, fg in enumerate((curses.COLOR_GREEN, curses.COLOR_YELLOW,
                                  curses.COLOR_RED, curses.COLOR_GREEN)):
            try:
                curses.init_pair(base + idx, fg, -1)
            except curses.error:
                pass
        self._colors_ready = True

    def _pair(self, idx):
        return curses.color_pair(self.color_base + idx) if curses.has_colors() else 0

    def color_for(self, pct):
        if pct >= 85:
            return self._pair(2)
        if pct >= 60:
            return self._pair(1)
        return self._pair(0)

    def draw_box(self, win, y, x, h, w, title=""):
        try:
            win.addch(y, x, curses.ACS_ULCORNER)
            win.addch(y, x + w - 1, curses.ACS_URCORNER)
            win.addch(y + h - 1, x, curses.ACS_LLCORNER)
            win.addch(y + h - 1, x + w - 1, curses.ACS_LRCORNER)
            for i in range(1, w - 1):
                win.addch(y, x + i, curses.ACS_HLINE)
                win.addch(y + h - 1, x + i, curses.ACS_HLINE)
            for i in range(1, h - 1):
                win.addch(y + i, x, curses.ACS_VLINE)
                win.addch(y + i, x + w - 1, curses.ACS_VLINE)
            if title:
                label = " " + title + " "
                win.addstr(y, x + 2, label[: w - 4], self._pair(0) | curses.A_BOLD)
        except curses.error:
            pass

    def draw_cpu_line(self, win, y, x, label, pct, label_w, bar_w, inactive=False):
        try:
            attr = self._pair(2) if inactive else self.color_for(pct)
            win.addstr(y, x, label.ljust(label_w)[:label_w], attr)
            shown_pct = 0.0 if inactive else pct
            bar = make_bar(shown_pct, bar_w)
            win.addstr(y, x + label_w, bar, attr)
            suffix = "   OFF" if inactive else "%5.1f%%" % pct
            win.addstr(y, x + label_w + bar_w + 1, suffix, attr)
        except curses.error:
            pass

    def draw(self, win, force=False, embedded=False, extra=None):
        """Desenha telemetria. embedded=True: win é o derwin da direita."""
        if not self._colors_ready:
            self.init_colors()

        now = time.monotonic()
        if not force and (now - self.last_draw) < self.refresh_seconds:
            return False
        self.last_draw = now

        if not self.prev_cpu:
            self.prev_cpu = read_cpu_times()
            time.sleep(0.05)

        if embedded:
            panel = win
            total_h, panel_w = panel.getmaxyx()
        else:
            panel = win
            total_h = curses.LINES
            _, _, panel_w = layout_right_panel(curses.COLS)

        inner_x = 0
        inner_w = max(1, panel_w - 1)
        extra = extra or {}
        n_workers = extra.get("n_workers")
        n_cores = extra.get("n_cores")

        try:
            panel.erase()
        except curses.error:
            pass

        if panel_w < 18 or total_h < 8:
            try:
                panel.addstr(0, 0, "Painel estreito", self._pair(2))
            except curses.error:
                pass
            return True

        curr_cpu = read_cpu_times()
        load1, load5, load15 = read_loadavg()
        mem = read_meminfo()

        cores = sorted(
            (k for k in curr_cpu if k.startswith("cpu") and k != "cpu"),
            key=lambda s: int(s[3:]) if s[3:].isdigit() else 0,
        )

        try:
            title = "TELEMETRIA"
            panel.addstr(0, 1, title[:inner_w - 2], self._pair(0) | curses.A_BOLD)
            clock = time.strftime("%H:%M:%S")
            if len(clock) + 2 < inner_w:
                panel.addstr(0, inner_w - len(clock) - 1, clock, self._pair(0))
        except curses.error:
            pass

        cpu_box_y = 1
        cpu_box_h = min(len(cores) + 4, total_h - 2)
        if cpu_box_h >= 4 and inner_w >= 8:
            self.draw_box(panel, cpu_box_y, inner_x, cpu_box_h, inner_w, title="CPU")

            row = cpu_box_y + 1
            label_w = 5
            bar_w = max(3, inner_w - label_w - 8)

            agg = cpu_percent(self.prev_cpu.get("cpu"), curr_cpu.get("cpu"))
            self.draw_cpu_line(panel, row, 1, "ALL", agg, label_w, bar_w)
            row += 1

            for name in cores:
                if row >= cpu_box_y + cpu_box_h - 1:
                    break
                pct = cpu_percent(self.prev_cpu.get(name), curr_cpu.get(name))
                core_idx = int(name[3:]) if name[3:].isdigit() else 0
                nuc_num = core_idx + 1
                short = "n%d" % nuc_num
                inactive = (
                    n_workers is not None
                    and n_cores is not None
                    and core_idx >= n_workers
                )
                self.draw_cpu_line(
                    panel, row, 1, short, pct, label_w, bar_w, inactive=inactive,
                )
                row += 1

            try:
                load_str = "load %.2f %.2f %.2f" % (load1, load5, load15)
                if row < total_h:
                    panel.addstr(row, 2, load_str[:inner_w - 3], self._pair(0))
            except curses.error:
                pass

        mem_box_y = cpu_box_y + cpu_box_h
        mem_box_h = 6
        if mem_box_y + mem_box_h < total_h and inner_w >= 8:
            self.draw_box(panel, mem_box_y, inner_x, mem_box_h, inner_w, title="MEM")

            used, total = mem_used_kib(mem)
            mem_pct = (100.0 * used / total) if total > 0 else 0.0
            swap_total = mem.get("SwapTotal", 0)
            swap_used = swap_total - mem.get("SwapFree", 0)
            swap_pct = (100.0 * swap_used / swap_total) if swap_total > 0 else 0.0
            bar_w = max(3, inner_w - 8)

            mrow = mem_box_y + 1
            try:
                panel.addstr(mrow, 2, "RAM %s" % make_bar(mem_pct, bar_w), self.color_for(mem_pct))
                panel.addstr(mrow + 1, 2, "Use %s %4.1f%%" % (fmt_size(used), mem_pct), self._pair(0))
                panel.addstr(mrow + 2, 2, "Tot %s" % fmt_size(total), self._pair(0))
                panel.addstr(mrow + 3, 2, "SWP %s" % make_bar(swap_pct, bar_w), self.color_for(swap_pct))
            except curses.error:
                pass

        try:
            if total_h > 0:
                if n_workers is not None and n_cores is not None:
                    if n_workers < n_cores:
                        footer = "Nuc 1-%d ativos (%d-%d off)  [q]" % (
                            n_workers, n_workers + 1, n_cores)
                    else:
                        footer = "Nuc 1-%d todos ativos  [q]" % n_cores
                else:
                    footer = "[q] sair"
                panel.addstr(total_h - 1, 1, footer[:inner_w], self._pair(0) | curses.A_DIM)
        except curses.error:
            pass

        if not embedded:
            try:
                win.refresh()
            except curses.error:
                pass

        self.prev_cpu = curr_cpu
        return True

    def tick(self, win, embedded=True, extra=None):
        return self.draw(win, force=False, embedded=embedded, extra=extra)


class SnakeMemoryMonitor(TelemetryMonitor):
    """Telemetria do Snake: memória residente (RSS) e memória virtual (VmSize)."""

    def draw(self, win, force=False, embedded=False, extra=None):
        if not self._colors_ready:
            self.init_colors()

        now = time.monotonic()
        if not force and (now - self.last_draw) < self.refresh_seconds:
            return False
        self.last_draw = now

        if embedded:
            panel = win
            total_h, panel_w = panel.getmaxyx()
        else:
            panel = win
            total_h = curses.LINES
            _, _, panel_w = layout_right_panel(curses.COLS)

        inner_w = max(1, panel_w - 1)
        extra = extra or {}
        leaked_mb = extra.get("leaked_mb", 0.0)
        score = extra.get("score", 0)
        ram_half = extra.get("ram_half", False)
        i_swap = extra.get("i_swap_active", ram_half)
        u_hybrid = extra.get("u_hybrid_enabled", extra.get("ram_only", False))
        memory_phase = extra.get("memory_phase", "ram")
        ram_fill_pct = extra.get("ram_fill_pct", 0.0)
        ram_blocks = extra.get("ram_blocks", 0)
        virt_blocks = extra.get("virt_blocks", 0)
        virt_only_kib = extra.get("virt_only_kib")
        n_workers = extra.get("n_workers")
        n_cores = extra.get("n_cores")
        cpu_change_msg = extra.get("cpu_change_msg", "")

        try:
            panel.erase()
        except curses.error:
            pass

        if panel_w < 18 or total_h < 8:
            try:
                panel.addstr(0, 0, "Painel estreito", self._pair(2))
            except curses.error:
                pass
            return True

        proc = read_proc_status()
        mem = read_meminfo()
        sys_total = mem.get("MemTotal", 0) or 1

        rss = proc.get("VmRSS", 0)
        vsize = proc.get("VmSize", 0)
        vswap = proc.get("VmSwap", 0)

        rss_limit = extra.get("rss_limit_kib", sys_total) or sys_total
        vm_limit = extra.get("vm_limit_kib", sys_total) or sys_total
        phase_is_hybrid = memory_phase == "hybrid"
        phase_is_virtual = memory_phase == "virtual"
        resident_pool_kib = extra.get("resident_pool_kib")
        rss_bar_base = rss_limit if phase_is_hybrid else sys_total
        if virt_only_kib is not None:
            vm_display_kib = virt_only_kib
            vm_bar_base = max(vm_limit, virt_only_kib, 1)
        else:
            vm_display_kib = vsize
            vm_bar_base = vm_limit if u_hybrid else sys_total

        rss_pct = min(100.0, 100.0 * rss / rss_bar_base) if rss_bar_base else 0.0
        vm_pct = min(100.0, 100.0 * vm_display_kib / vm_bar_base) if vm_bar_base else 0.0
        bar_w = max(3, inner_w - 10)
        if phase_is_hybrid:
            phase_txt = "50/50 RAM+VM"
        elif not u_hybrid:
            phase_txt = "SO RAM"
        elif phase_is_virtual:
            phase_txt = "VIRTUAL"
        else:
            phase_txt = "RAM"

        try:
            panel.addstr(0, 1, "SNAKE :: MEM", self._pair(0) | curses.A_BOLD)
            clock = time.strftime("%H:%M:%S")
            if len(clock) + 2 < inner_w:
                panel.addstr(0, inner_w - len(clock) - 1, clock, self._pair(0))
        except curses.error:
            pass

        box_y = 1
        box_h = min(6, total_h - 2)
        if box_h >= 5 and inner_w >= 8:
            self.draw_box(panel, box_y, 0, box_h, inner_w, title="FASE")

            row = box_y + 1
            try:
                panel.addstr(row, 2, "Atual: %s" % phase_txt, self._pair(0) | curses.A_BOLD)
                panel.addstr(row + 1, 2, "Bl RAM:%d VM:%d" % (ram_blocks, virt_blocks), self._pair(0))
                if phase_is_hybrid:
                    panel.addstr(row + 2, 2, "RAM>10%% U ON", self._pair(0))
                    panel.addstr(row + 3, 2, "50/50 por comida", self._pair(0))
                elif i_swap:
                    panel.addstr(row + 2, 2, "I: metade RAM", self._pair(0))
                    panel.addstr(row + 3, 2, "movida p/ VM", self._pair(0))
                elif u_hybrid and ram_fill_pct < 10.0:
                    panel.addstr(row + 2, 2, "U ON <10%% RAM", self._pair(0))
                    panel.addstr(row + 3, 2, "so RAM ainda", self._pair(0))
                elif not u_hybrid:
                    panel.addstr(row + 2, 2, "U OFF", self._pair(0))
                    panel.addstr(row + 3, 2, "so RAM fisica", self._pair(0))
                else:
                    panel.addstr(row + 2, 2, "Enchendo RSS", self._pair(0))
                    panel.addstr(row + 3, 2, "ate o limite", self._pair(0))
            except curses.error:
                pass

        cpu_box_y = box_y + box_h
        cpu_box_h = 0
        if n_workers is not None and n_cores is not None and inner_w >= 8:
            if not self.prev_cpu:
                self.prev_cpu = read_cpu_times()
            curr_cpu = read_cpu_times()
            cores = sorted(
                (k for k in curr_cpu if k.startswith("cpu") and k != "cpu"),
                key=lambda s: int(s[3:]) if s[3:].isdigit() else 0,
            )[:n_cores]
            cpu_box_h = min(len(cores) + 3, max(4, total_h - cpu_box_y - 14))
            if cpu_box_h >= 4 and cpu_box_y + cpu_box_h < total_h - 10:
                self.draw_box(panel, cpu_box_y, 0, cpu_box_h, inner_w, title="CPU")
                row = cpu_box_y + 1
                label_w = 3
                bar_w = max(3, inner_w - label_w - 8)
                agg = cpu_percent(self.prev_cpu.get("cpu"), curr_cpu.get("cpu"))
                self.draw_cpu_line(panel, row, 1, "ALL", agg, label_w, bar_w)
                row += 1
                for name in cores:
                    if row >= cpu_box_y + cpu_box_h - 1:
                        break
                    core_idx = int(name[3:]) if name[3:].isdigit() else 0
                    if core_idx >= n_cores:
                        continue
                    pct = cpu_percent(self.prev_cpu.get(name), curr_cpu.get(name))
                    short = "n%d" % (core_idx + 1)
                    inactive = core_idx >= n_workers
                    self.draw_cpu_line(
                        panel, row, 1, short, pct, label_w, bar_w, inactive=inactive,
                    )
                    row += 1
                self.prev_cpu = curr_cpu

        proc_box_y = cpu_box_y + cpu_box_h
        proc_box_h = min(8, total_h - proc_box_y - 8)
        if proc_box_h >= 6 and inner_w >= 8:
            self.draw_box(panel, proc_box_y, 0, proc_box_h, inner_w, title="PROCESSO")

            row = proc_box_y + 1
            try:
                panel.addstr(row, 2, "RSS %s" % make_bar(rss_pct, bar_w), self.color_for(rss_pct))
                panel.addstr(row + 1, 2, "Res %s (%4.1f%%)" % (fmt_size(rss), rss_pct), self._pair(0))
                lim_rss = "Lim %s" % fmt_size(rss_limit)
                panel.addstr(row + 2, 2, lim_rss[:inner_w - 3], self._pair(0))
                panel.addstr(row + 3, 2, "VM  %s" % make_bar(vm_pct, bar_w), self.color_for(vm_pct))
                panel.addstr(row + 4, 2, "Virt %s (%4.1f%%)" % (
                    fmt_size(vm_display_kib), vm_pct), self._pair(0))
                lim_vm = "Lim %s" % fmt_size(vm_limit)
                if not u_hybrid and virt_blocks == 0 and not i_swap:
                    lim_vm = "Lim vazia"
                elif phase_is_hybrid:
                    lim_vm += " (50/50)"
                elif i_swap:
                    lim_vm += " (I swap)"
                elif phase_is_virtual:
                    lim_vm += " (*)"
                panel.addstr(row + 5, 2, lim_vm[:inner_w - 3], self._pair(0))
                if resident_pool_kib is not None and row + 6 < proc_box_y + proc_box_h:
                    panel.addstr(row + 6, 2, "Pool R:%s V:%s" % (
                        fmt_size(resident_pool_kib), fmt_size(virt_only_kib or 0)),
                        self._pair(0))
                elif vswap > 0 and row + 6 < proc_box_y + proc_box_h:
                    panel.addstr(row + 6, 2, "Swap %s" % fmt_size(vswap), self.color_for(85))
            except curses.error:
                pass

        opt_box_y = proc_box_y + proc_box_h
        opt_box_h = 7
        if opt_box_y + opt_box_h < total_h and inner_w >= 8:
            self.draw_box(panel, opt_box_y, 0, opt_box_h, inner_w, title="OPCOES")

            try:
                u_state = "ON " if u_hybrid else "OFF"
                i_state = "RAM->VM" if i_swap else "OFF"
                panel.addstr(opt_box_y + 1, 2, "U RAM+VM  [%s]" % u_state,
                             self._pair(0) | (curses.A_BOLD if u_hybrid else 0))
                panel.addstr(opt_box_y + 2, 2, "  >10%% 50/50", self._pair(0) | curses.A_DIM)
                panel.addstr(opt_box_y + 3, 2, "I RAM->VM [%s]" % i_state,
                             self._pair(0) | (curses.A_BOLD if i_swap else 0))
                panel.addstr(opt_box_y + 4, 2, "  metade swap", self._pair(0) | curses.A_DIM)
                panel.addstr(opt_box_y + 5, 2, "Leak %.0f S:%d" % (leaked_mb, score), self._pair(0))
            except curses.error:
                pass


        try:
            if total_h > 0:
                if n_workers is not None and n_cores is not None:
                    footer = "Nuc 1-%d/%d  [/]  U/I  [q]" % (n_workers, n_cores)
                else:
                    footer = "U/I toggle  [q] sair"
                if cpu_change_msg:
                    footer = cpu_change_msg[:inner_w - 1]
                panel.addstr(total_h - 1, 1, footer[:inner_w - 1], self._pair(0) | curses.A_DIM)
        except curses.error:
            pass

        if not embedded:
            try:
                win.refresh()
            except curses.error:
                pass

        return True

    def tick(self, win, embedded=True, extra=None):
        return self.draw(win, force=False, embedded=embedded, extra=extra)


def run(stdscr):
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)

    total_h, total_w = stdscr.getmaxyx()
    left_w, _, right_w = layout_right_panel(total_w)
    tel_win = stdscr.derwin(total_h, right_w, 0, left_w)

    monitor = TelemetryMonitor()
    monitor.init_colors()

    while True:
        key = stdscr.getch()
        while key != -1:
            if key in (ord("q"), ord("Q")):
                return
            key = stdscr.getch()

        if monitor.tick(tel_win, embedded=True):
            try:
                for y in range(total_h):
                    stdscr.addch(y, left_w, curses.ACS_VLINE)
            except curses.error:
                pass
            tel_win.noutrefresh()
            curses.doupdate()
        else:
            time.sleep(0.02)


def main():
    if not sys.platform.startswith("linux"):
        sys.stderr.write(
            "Aviso: telemetria.py le /proc e foi feito para Linux.\n"
        )
    curses.wrapper(run)


if __name__ == "__main__":
    main()
