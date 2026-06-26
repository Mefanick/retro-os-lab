#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
menu.py
=======

Dashboard TUI principal do Retro-OS Lab (Linux minimalista / Buildroot).

Apresenta um menu centralizado para abrir os modulos de telemetria, stress de
CPU (BFS) e Snake (memory eater). Cada opcao e executada via subprocess; ao
retornar, o menu e redesenhado com o terminal restaurado.

---------------------------------------------------------------------------
AUTO-START NO LOGIN DO ROOT (Buildroot / TTY)
---------------------------------------------------------------------------
Para abrir este menu automaticamente ao logar como root, adicione ao final
de ~/.profile ou ~/.bashrc (ajuste o caminho absoluto):

    # Retro-OS Lab — menu principal no login
    if [ -z "$MENU_SKIP" ] && [ "$(tty)" = "/dev/tty1" ]; then
        export MENU_SKIP=1
        python3 /caminho/para/menu.py || true
    fi

Ou, de forma mais simples (sempre que abrir um shell interativo):

    python3 /caminho/para/menu.py

Para evitar loop infinito ao sair do menu, use MENU_SKIP ou chame apenas em
tty1 conforme o exemplo acima.

Uso manual:
    python3 menu.py

Dependencias: apenas biblioteca padrao (os, sys, subprocess, curses, time).
"""

import curses
import os
import subprocess
import sys
import time

# -----------------------------------------------------------------------------
# CONFIGURACAO
# -----------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# (rotulo exibido, nome do arquivo .py ou None para sair)
MENU_ITEMS = (
    ("Telemetria", "telemetria.py"),
    ("Stress CPU (BFS)", "labirinto_bfs_burner.py"),
    ("Snake (Memory)", "snake_memory_eater.py"),
    ("Sair", None),
)

APP_TITLE = "RETRO-OS LAB"
APP_SUBTITLE = "Dashboard do sistema"
FOOTER_HINT = "Setas: navegar   Enter: abrir   Ctrl+C: sair seguro"


# -----------------------------------------------------------------------------
# UTILITARIOS DE TERMINAL
# -----------------------------------------------------------------------------
def _script_path(filename):
    """Caminho absoluto de um script filho no mesmo diretorio do menu."""
    return os.path.join(SCRIPT_DIR, filename)


def _clear_screen_fallback():
    """Limpa a tela apos subprocess (quando curses ainda nao foi reativado)."""
    sys.stdout.write("\033[2J\033[H\033[0m")
    sys.stdout.flush()


def run_child_script(filename):
    """Executa um script Python filho de forma controlada.

    Salva o estado curses, libera o terminal para o filho, aguarda o termino
    e restaura o modo curses para o menu continuar desenhando corretamente.
    """
    path = _script_path(filename)
    if not os.path.isfile(path):
        curses.endwin()
        print("ERRO: script nao encontrado: %s" % path)
        print("Pressione Enter para voltar ao menu...")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
        curses.reset_prog_mode()
        curses.refresh()
        return 1

    # Salva modo curses e entrega o terminal ao processo filho.
    curses.def_prog_mode()
    curses.endwin()

    exit_code = 0
    try:
        result = subprocess.run(
            [sys.executable, path],
            cwd=SCRIPT_DIR,
        )
        exit_code = result.returncode
    except KeyboardInterrupt:
        print("\n[menu] Interrompido pelo usuario.")
        exit_code = 130
    except OSError as exc:
        print("\n[menu] Falha ao executar %s: %s" % (filename, exc))
        exit_code = 1
    finally:
        _clear_screen_fallback()
        if exit_code not in (0, None):
            print("[menu] %s encerrou com codigo %s." % (filename, exit_code))
            print("Pressione Enter para voltar ao menu...")
            try:
                input()
            except (EOFError, KeyboardInterrupt):
                pass
        curses.reset_prog_mode()
        curses.refresh()

    return exit_code


# -----------------------------------------------------------------------------
# DESENHO TUI
# -----------------------------------------------------------------------------
def _init_colors():
    """Paleta minimalista: verde sobre fundo padrao (preto em TTY classico)."""
    if not curses.has_colors():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
    except curses.error:
        pass
    # Par 1: texto principal (verde)
    curses.init_pair(1, curses.COLOR_GREEN, -1)
    # Par 2: item selecionado (verde reverso / destaque)
    curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_GREEN)
    # Par 3: bordas e titulos (verde intenso)
    curses.init_pair(3, curses.COLOR_GREEN, -1)
    # Par 4: texto secundario (dim)
    curses.init_pair(4, curses.COLOR_GREEN, -1)


def _pair(n, bold=False, dim=False):
    attr = curses.color_pair(n) if curses.has_colors() else 0
    if bold:
        attr |= curses.A_BOLD
    if dim:
        attr |= curses.A_DIM
    return attr


def _box_width():
    """Largura interna do quadro do menu."""
    labels = [item[0] for item in MENU_ITEMS]
    return max(len(APP_TITLE), len(APP_SUBTITLE), max(len(l) for l in labels)) + 8


def _draw_border(win, y, x, h, w, attr):
    """Desenha caixa com caracteres ASCII duplos (estilo terminal classico)."""
    try:
        win.addstr(y, x, "+" + "-" * (w - 2) + "+", attr)
        for row in range(1, h - 1):
            win.addstr(y + row, x, "|", attr)
            win.addstr(y + row, x + w - 1, "|", attr)
        win.addstr(y + h - 1, x, "+" + "-" * (w - 2) + "+", attr)
    except curses.error:
        pass


def _centered_origin(total, length):
    return max(0, (total - length) // 2)


def draw_menu(stdscr, selected):
    """Redesenha o menu centralizado."""
    stdscr.erase()
    height, width = stdscr.getmaxyx()

    if height < 10 or width < 40:
        try:
            stdscr.addstr(0, 0, "Terminal pequeno. Redimensione a janela.")
        except curses.error:
            pass
        stdscr.refresh()
        return

    inner_w = min(_box_width(), width - 4)
    inner_h = len(MENU_ITEMS) + 8
    box_x = _centered_origin(width, inner_w + 2)
    box_y = _centered_origin(height, inner_h + 2)

    attr_border = _pair(3, bold=True)
    attr_title = _pair(1, bold=True)
    attr_sub = _pair(4, dim=True)
    attr_item = _pair(1)
    attr_sel = _pair(2, bold=True)
    attr_footer = _pair(4, dim=True)

    _draw_border(stdscr, box_y, box_x, inner_h + 2, inner_w + 2, attr_border)

    row = box_y + 2
    col = box_x + 2
    try:
        stdscr.addstr(row, _centered_origin(width, len(APP_TITLE)), APP_TITLE, attr_title)
        row += 1
        stdscr.addstr(row, _centered_origin(width, len(APP_SUBTITLE)), APP_SUBTITLE, attr_sub)
        row += 2

        for idx, (label, _) in enumerate(MENU_ITEMS):
            prefix = "> " if idx == selected else "  "
            line = prefix + label
            line_x = box_x + (inner_w + 2 - len(line)) // 2
            if idx == selected:
                # Barra de selecao com fundo verde
                pad = inner_w - len(line)
                bar = (" " * max(0, (pad // 2))) + line + (" " * max(0, pad - pad // 2))
                stdscr.addstr(row, box_x + 1, bar[:inner_w], attr_sel)
            else:
                stdscr.addstr(row, line_x, line, attr_item)
            row += 1

        footer_y = min(height - 2, box_y + inner_h + 1)
        stdscr.addstr(footer_y, _centered_origin(width, len(FOOTER_HINT)), FOOTER_HINT, attr_footer)
    except curses.error:
        pass

    stdscr.refresh()


# -----------------------------------------------------------------------------
# LOOP PRINCIPAL
# -----------------------------------------------------------------------------
def run_menu(stdscr):
    """Loop de navegacao e disparo dos modulos."""
    curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.nodelay(False)
    _init_colors()

    selected = 0
    draw_menu(stdscr, selected)

    while True:
        try:
            key = stdscr.getch()
        except curses.error:
            time.sleep(0.05)
            continue

        if key in (curses.KEY_UP, ord("k"), ord("K")):
            selected = (selected - 1) % len(MENU_ITEMS)
            draw_menu(stdscr, selected)
        elif key in (curses.KEY_DOWN, ord("j"), ord("J")):
            selected = (selected + 1) % len(MENU_ITEMS)
            draw_menu(stdscr, selected)
        elif key in (curses.KEY_ENTER, 10, 13, ord("\n"), ord(" ")):
            label, script = MENU_ITEMS[selected]
            if script is None:
                break
            run_child_script(script)
            draw_menu(stdscr, selected)
        elif key in (ord("q"), ord("Q"), 27):  # q ou Esc
            break

    return 0


def main():
    """Ponto de entrada: envolve o menu em curses.wrapper para restaurar o TTY."""
    try:
        curses.wrapper(run_menu)
    except KeyboardInterrupt:
        pass
    except curses.error as exc:
        _clear_screen_fallback()
        print("[menu] Erro curses: %s" % exc)
        return 1
    finally:
        _clear_screen_fallback()

    print("Retro-OS Lab encerrado. Ate logo.")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
