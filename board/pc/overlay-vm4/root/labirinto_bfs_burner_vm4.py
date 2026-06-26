#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
labirinto_bfs_burner_vm4.py
===========================

Versao do gerador de carga BFS para VM com 4 nucleos.
Identico ao labirinto_bfs_burner.py, mas com limite fixo de 4 workers
(1 processo por nucleo, afinidade CPU 1..4).

Controles:
  q / Ctrl+C  -> sair
  p           -> pausar / retomar
  <- / ->      -> menos / mais nucleos ativos (1..4)

Uso:
    python3 labirinto_bfs_burner_vm4.py
"""

import curses
import os
import random
import signal
import time
from collections import deque
from multiprocessing import get_context
from queue import Empty

from telemetria import TelemetryMonitor, layout_right_panel, refresh_split_layout

# =============================================================================
# VM: limite fixo de nucleos
# =============================================================================
MAX_CORES = 4

# =============================================================================
# PARAMETROS DE CARGA (ajustados para VM pequena)
# =============================================================================
MAZE_SIZE = 180
WALL_DENSITY = 0.28

DUTY_ON = 0.80
DUTY_OFF = 0.20

WORKER_NICE = 10
MAIN_NICE = 5

MAX_BURN_SECONDS = 60
COOLDOWN_SECONDS = 8

RENDER_FPS = 12

CH_WALL = "#"
CH_FREE = " "
CH_VISITED = "."
CH_PATH = "*"
CH_START = "S"
CH_GOAL = "E"


def effective_core_count():
    """Retorna quantos nucleos esta VM pode usar (max 4)."""
    return min(os.cpu_count() or 1, MAX_CORES)


# =============================================================================
# VISUALIZACAO DO LABIRINTO
# =============================================================================
class MazeAnimator:
    def __init__(self, win, density=WALL_DENSITY):
        self.win = win
        self.density = density
        self.grid = None
        self.size = 0
        self.visited = set()
        self.parent = {}
        self.queue = deque()
        self.goal = (0, 0)
        self.found = False
        self.path = []
        self.phase = "solving"
        self.pause_until = 0.0
        self.nodes_expanded = 0
        self._reset()

    def _fit_size(self):
        gh, gw = self.win.getmaxyx()
        usable_h = max(5, gh - 6)
        usable_w = max(5, gw - 2)
        return min(usable_h, usable_w, 48)

    def _reset(self):
        self.size = self._fit_size()
        seed = random.randint(0, 999_999)
        self.grid = generate_maze(self.size, self.density, seed)
        self.goal = (self.size - 1, self.size - 1)
        self.visited = {(0, 0)}
        self.parent = {(0, 0): None}
        self.queue = deque([(0, 0)])
        self.found = False
        self.path = []
        self.phase = "solving"
        self.nodes_expanded = 0

    def step(self):
        now = time.monotonic()
        if self.phase == "pause":
            if now >= self.pause_until:
                self._reset()
            return

        if self.phase == "path":
            if self.path:
                self.path.pop()
            else:
                self.phase = "pause"
                self.pause_until = now + 0.6
            return

        if not self.queue:
            self.phase = "pause"
            self.pause_until = now + 0.6
            return

        y, x = self.queue.popleft()
        self.nodes_expanded += 1
        if (y, x) == self.goal:
            self.found = True
            self._reconstruct_path()
            self.phase = "path"
            return

        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ny, nx = y + dy, x + dx
            if 0 <= ny < self.size and 0 <= nx < self.size:
                if (ny, nx) not in self.visited and self.grid[ny][nx] == 0:
                    self.visited.add((ny, nx))
                    self.parent[(ny, nx)] = (y, x)
                    self.queue.append((ny, nx))

    def _reconstruct_path(self):
        cur = self.goal
        trail = []
        while cur is not None:
            trail.append(cur)
            cur = self.parent.get(cur)
        self.path = trail

    def draw(self, hud_lines, n_workers=1, n_cores=1):
        self.win.erase()
        self.win.box()

        gh, gw = self.win.getmaxyx()
        offset_y = 1
        offset_x = max(0, (gw - self.size) // 2)

        color_wall = curses.color_pair(2) if curses.has_colors() else 0
        color_path = curses.color_pair(3) if curses.has_colors() else 0
        color_visit = curses.color_pair(4) if curses.has_colors() else 0
        color_hud = curses.color_pair(1) if curses.has_colors() else 0
        color_cpu_on = curses.color_pair(3) if curses.has_colors() else 0
        color_cpu_off = curses.color_pair(2) if curses.has_colors() else 0

        path_set = set(self.path)
        maze_bottom = offset_y + self.size

        try:
            for y in range(self.size):
                for x in range(self.size):
                    py = offset_y + y
                    px = offset_x + x
                    if py >= maze_bottom or px >= gw - 1:
                        continue
                    if self.grid[y][x] == 1:
                        ch = CH_WALL
                        attr = color_wall
                    elif (y, x) in path_set:
                        ch = CH_PATH
                        attr = color_path
                    elif (y, x) in self.visited:
                        ch = CH_VISITED
                        attr = color_visit
                    else:
                        ch = CH_FREE
                        attr = 0
                    if (y, x) == (0, 0):
                        ch = CH_START
                    elif (y, x) == self.goal:
                        ch = CH_GOAL
                    self.win.addch(py, px, ch, attr)

            status = hud_lines[0][: gw - 4] if hud_lines else ""
            self.win.addstr(0, 2, status, color_hud)

            if gh > 4:
                bar_w = min(n_cores, max(4, gw - 22))
                bar = _cpu_bar(n_workers, n_cores, bar_w)
                cpu_y = gh - 3
                label = "CPU "
                self.win.addstr(cpu_y, 2, label, color_hud)
                col = 2 + len(label)
                for i, ch in enumerate(bar):
                    if col + i >= gw - 1:
                        break
                    attr = color_cpu_on if (i > 0 and ch == "#") else color_hud
                    if ch == "-":
                        attr = color_cpu_off
                    self.win.addch(cpu_y, col + i, ch, attr)
                count_txt = " nuc1-%d/%d" % (n_workers, n_cores)
                if col + len(bar) + len(count_txt) < gw - 1:
                    self.win.addstr(cpu_y, col + len(bar), count_txt, color_hud)

                icon_y = gh - 2
                self.win.addstr(icon_y, 2, "Nuc:", color_hud | curses.A_DIM)
                col = 6
                for i in range(n_cores):
                    nuc_num = i + 1
                    active = i < n_workers
                    token = ("%d#" if active else "%d-") % nuc_num
                    if col + len(token) >= gw - 1:
                        break
                    attr = color_cpu_on if active else color_cpu_off
                    self.win.addstr(icon_y, col, token, attr)
                    col += len(token)

            if gh > 2:
                hint = "<- menos nucleos   mais ->  [p][q]  VM4"
                self.win.addstr(gh - 1, 2, hint[: gw - 3], color_hud | curses.A_DIM)
        except curses.error:
            pass


# =============================================================================
# BFS (workers)
# =============================================================================
def generate_maze(size, density, seed):
    rng = random.Random(seed)
    grid = [
        [1 if rng.random() < density else 0 for _ in range(size)]
        for _ in range(size)
    ]
    grid[0][0] = 0
    grid[size - 1][size - 1] = 0
    return grid


def bfs_solve(grid):
    size = len(grid)
    start = (0, 0)
    goal = (size - 1, size - 1)

    visited = [[False] * size for _ in range(size)]
    visited[0][0] = True
    queue = deque()
    queue.append((start, 1))
    nodes_expanded = 0

    while queue:
        (y, x), dist = queue.popleft()
        nodes_expanded += 1
        if (y, x) == goal:
            return True, nodes_expanded, dist
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ny, nx = y + dy, x + dx
            if 0 <= ny < size and 0 <= nx < size:
                if not visited[ny][nx] and grid[ny][nx] == 0:
                    visited[ny][nx] = True
                    queue.append(((ny, nx), dist + 1))

    return False, nodes_expanded, 0


try:
    MP_CTX = get_context("spawn")
except ValueError:
    MP_CTX = get_context("fork")


def _run_bfs_job(args):
    size, density, seed = args
    t0 = time.monotonic()
    grid = generate_maze(size, density, seed)
    found, nodes, path_len = bfs_solve(grid)
    elapsed = time.monotonic() - t0

    if DUTY_ON > 0 and DUTY_OFF > 0:
        time.sleep(elapsed * (DUTY_OFF / DUTY_ON))

    return {
        "pid": os.getpid(),
        "found": found,
        "nodes": nodes,
        "path_len": path_len,
        "elapsed": elapsed,
    }


def _pin_process_to_cpu(core_id):
    if hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(0, {core_id})
            return True
        except OSError:
            pass
    return False


def _pin_main_to_ui_core():
    _pin_process_to_cpu(0)


def _worker_main(core_id, active_workers, stopped, task_queue, result_queue):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _pin_process_to_cpu(core_id)
    if hasattr(os, "nice"):
        try:
            os.nice(WORKER_NICE)
        except OSError:
            pass

    while not stopped.value:
        while core_id >= active_workers.value and not stopped.value:
            time.sleep(0.05)
        if stopped.value:
            break
        try:
            args = task_queue.get(timeout=0.15)
        except Empty:
            continue
        if args is None:
            break
        _pin_process_to_cpu(core_id)
        try:
            result = _run_bfs_job(args)
            result["core"] = core_id
            result_queue.put(result)
        except Exception:
            pass


class BurnWorkerPool:
    def __init__(self, n_cores, n_active=None):
        self.n_cores = n_cores
        n_active = n_active if n_active is not None else n_cores
        self.active = MP_CTX.Value("i", n_active)
        self.stopped = MP_CTX.Value("i", 0)
        self.task_queue = MP_CTX.Queue(maxsize=max(4, n_cores * 4))
        self.result_queue = MP_CTX.Queue()
        self.procs = []
        for core_id in range(n_cores):
            p = MP_CTX.Process(
                target=_worker_main,
                args=(core_id, self.active, self.stopped, self.task_queue, self.result_queue),
                daemon=True,
            )
            p.start()
            self.procs.append(p)

    def set_active(self, n):
        self.active.value = max(1, min(self.n_cores, n))

    def suspend(self):
        self.active.value = 0

    def resume(self, n):
        self.active.value = max(1, min(self.n_cores, n))

    def submit(self, args):
        try:
            self.task_queue.put_nowait(args)
            return True
        except Exception:
            return False

    def collect(self):
        results = []
        while True:
            try:
                results.append(self.result_queue.get_nowait())
            except Empty:
                break
        return results

    def shutdown(self):
        self.stopped.value = 1
        for _ in self.procs:
            try:
                self.task_queue.put_nowait(None)
            except Exception:
                pass
        for p in self.procs:
            p.join(timeout=2)
            if p.is_alive():
                p.terminate()
                p.join(timeout=1)


STOP_REQUESTED = False


def _signal_handler(signum, frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True


def human(n):
    for unit in ("", "K", "M", "G", "T"):
        if abs(n) < 1000:
            return "%3.1f%s" % (n, unit)
        n /= 1000.0
    return "%.1fP" % n


def _cpu_bar(n_workers, n_cores, width=10):
    width = max(4, width)
    filled = int(round((n_workers / max(1, n_cores)) * width))
    filled = max(0, min(width, filled))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _build_hud(n_cores, n_workers, total_tasks, total_nodes, total_solved,
               start_time, state, extra=None):
    uptime = time.monotonic() - start_time
    rate_tasks = total_tasks / uptime if uptime > 0 else 0
    rate_nodes = total_nodes / uptime if uptime > 0 else 0
    header = "%s | %s tarefas (%s/s) | nos %s (%s/s) | ok %s" % (
        state, human(total_tasks), human(rate_tasks),
        human(total_nodes), human(rate_nodes), human(total_solved))
    if extra:
        header = extra + " | " + header
    return [header]


def run(stdscr):
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_WHITE, -1)
        curses.init_pair(3, curses.COLOR_GREEN, -1)
        curses.init_pair(4, curses.COLOR_BLUE, -1)

    total_h = curses.LINES
    total_w = curses.COLS
    left_width, _, right_w = layout_right_panel(total_w)

    if left_width < 12 or total_h < 8 or right_w < 20:
        stdscr.nodelay(False)
        stdscr.addstr(0, 0, "Terminal pequeno demais. Aumente a janela e tente de novo.")
        stdscr.getch()
        return

    telemetry = TelemetryMonitor(color_base=5)
    telemetry.init_colors()

    telemetry_win = stdscr.derwin(total_h, right_w, 0, left_width)
    telemetry.draw(telemetry_win, embedded=True, force=True)

    game_win = stdscr.derwin(total_h, left_width, 0, 0)
    game_win.nodelay(True)
    maze = MazeAnimator(game_win)

    n_cores = effective_core_count()
    n_workers = n_cores
    cpu_change_msg = ""
    cpu_change_until = 0.0

    def present():
        telemetry.tick(
            telemetry_win,
            embedded=True,
            extra={"n_workers": n_workers, "n_cores": n_cores},
        )
        refresh_split_layout(stdscr, game_win, telemetry_win, left_width)

    if hasattr(os, "nice"):
        try:
            os.nice(MAIN_NICE)
        except OSError:
            pass
    _pin_main_to_ui_core()

    total_tasks = 0
    total_nodes = 0
    total_solved = 0
    per_pid_count = {}
    start_time = time.monotonic()
    burn_started = time.monotonic()

    paused = False
    state = "QUEIMANDO"
    seed_counter = 0
    last_render = 0.0
    render_interval = 1.0 / RENDER_FPS
    steps_per_frame = 3

    def new_task():
        nonlocal seed_counter
        seed_counter += 1
        return (MAZE_SIZE, WALL_DENSITY, seed_counter)

    def set_worker_count(count):
        nonlocal n_workers, cpu_change_msg, cpu_change_until
        count = max(1, min(n_cores, count))
        if count == n_workers:
            return
        n_workers = count
        pool.set_active(n_workers)
        if n_workers < n_cores:
            cpu_change_msg = "Ativos: nucleos 1-%d (ociosos %d-%d)" % (
                n_workers, n_workers + 1, n_cores)
        else:
            cpu_change_msg = "Ativos: todos nucleos 1-%d" % n_cores
        cpu_change_until = time.monotonic() + 1.5

    pool = BurnWorkerPool(n_cores, n_workers)
    pending_jobs = 0

    def draw_frame(state, extra=None):
        hud = _build_hud(
            n_cores, n_workers, total_tasks, total_nodes,
            total_solved, start_time, state, extra=extra,
        )
        if cpu_change_msg and time.monotonic() < cpu_change_until:
            hud[0] = cpu_change_msg + " | " + hud[0]
        maze.draw(hud, n_workers=n_workers, n_cores=n_cores)
        present()

    try:
        while True:
            if STOP_REQUESTED:
                break

            key = stdscr.getch()
            while key != -1:
                if key in (ord("q"), ord("Q")):
                    raise KeyboardInterrupt
                if key in (ord("p"), ord("P")):
                    paused = not paused
                    state = "PAUSADO" if paused else "QUEIMANDO"
                    if paused:
                        pool.suspend()
                    else:
                        pool.resume(n_workers)
                        burn_started = time.monotonic()
                if key in (curses.KEY_LEFT, ord("h"), ord("H")):
                    set_worker_count(n_workers - 1)
                if key in (curses.KEY_RIGHT, ord("l"), ord("L")):
                    set_worker_count(n_workers + 1)
                key = stdscr.getch()

            if (not paused) and (time.monotonic() - burn_started > MAX_BURN_SECONDS):
                state = "COOLDOWN"
                pool.suspend()
                pending_jobs = max(0, pending_jobs - len(pool.collect()))
                cd_end = time.monotonic() + COOLDOWN_SECONDS
                while time.monotonic() < cd_end and not STOP_REQUESTED:
                    remaining = cd_end - time.monotonic()
                    draw_frame(state, extra="Resfriando %4.1fs" % remaining)
                    time.sleep(0.1)
                    k = stdscr.getch()
                    while k != -1:
                        if k in (ord("q"), ord("Q")):
                            raise KeyboardInterrupt
                        if k in (curses.KEY_LEFT, ord("h"), ord("H")):
                            set_worker_count(n_workers - 1)
                        if k in (curses.KEY_RIGHT, ord("l"), ord("L")):
                            set_worker_count(n_workers + 1)
                        k = stdscr.getch()
                if STOP_REQUESTED:
                    break
                pool.resume(n_workers)
                burn_started = time.monotonic()
                state = "QUEIMANDO"

            if not paused:
                while pending_jobs < n_workers * 2:
                    if pool.submit(new_task()):
                        pending_jobs += 1
                    else:
                        break

            for res in pool.collect():
                pending_jobs = max(0, pending_jobs - 1)
                total_tasks += 1
                total_nodes += res["nodes"]
                total_solved += 1 if res["found"] else 0
                per_pid_count[res["pid"]] = per_pid_count.get(res["pid"], 0) + 1

            now = time.monotonic()
            if now - last_render >= render_interval:
                last_render = now
                if not paused:
                    for _ in range(steps_per_frame):
                        maze.step()
                draw_frame(state)

            time.sleep(0.01)

    except KeyboardInterrupt:
        pass
    finally:
        try:
            pool.shutdown()
        except Exception:
            pass


def main():
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    curses.wrapper(run)
    print("Encerrado com seguranca. VM4: max %d nucleo(s)." % MAX_CORES)


if __name__ == "__main__":
    main()
