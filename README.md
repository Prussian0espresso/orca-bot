# ORCA Queue

**English** · [Русский](README.ru.md) · [Українська](README.uk.md)

[![CI](https://github.com/Prussian0espresso/orca-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/Prussian0espresso/orca-bot/actions/workflows/ci.yml)
[![License: Unlicense](https://img.shields.io/badge/license-Unlicense-blue.svg)](LICENSE)

A job queue for the [ORCA](https://www.faccts.de/orca/) quantum chemistry package, with remote control from
Telegram and a desktop window on Linux.

Put `.inp` or `.xyz` files into a folder (or send them to the chat) and start the queue. ORCA Queue runs the
jobs one after another. It tracks SCF and geometry convergence, reports energies and final geometries, and
restarts failed jobs with adjusted settings.

![ORCA Queue desktop window](docs/screenshot.png)

> **ORCA is not included.** This is an independent project, not affiliated with FACCTs or the Max Planck
> Society. Download ORCA from [FACCTs](https://www.faccts.de/orca/) and use it under its own license.

## Features

- **Queue**: reorder, exclude and recompute jobs. Optional pause between jobs, waiting for the CPU to cool
  down, and quiet hours without notifications. The queue survives restarts of the bot or the computer, and a
  running ORCA process is re-attached.
- **Automatic restarts**:
  - SCF not converged → `SlowConv`, `MaxIter 500`.
  - Optimisation cycles exhausted → `MaxIter 300` from the last geometry.
  - Imaginary frequencies → the geometry is displaced along the mode and the job reruns as `Opt Freq`.
    A transition state (`OptTS`) is expected to keep exactly one imaginary mode.
- **Input generation** from `.xyz`: profiles `opt`, `freq`, `optfreq`, `sp`, `ts`; method, basis set,
  solvent, cores and memory. Composite `-3c` methods are handled.
- **Results**: table of E and G with ΔE/ΔG in kcal/mol, CSV export, archives of output files, the tail of
  any `.out` file.
- **Monitoring**: convergence criteria of the current optimisation step, CPU load and temperature
  (including throttling detection), memory and swap, disk space, laptop battery.
- **Files from the chat**: `/ls`, `/cd`, `/get`, `/zip`, `/find`, `/mv`, `/cp`, `/rm` (with confirmation).
- **Interface languages**: English, Russian, Ukrainian.

## Requirements

- **Linux** (the bot reads `/proc` and `/sys`; macOS and Windows are not supported).
- Python 3.8+, `python3-venv`, `python3-tk` for the window.
- ORCA 5 or 6, and OpenMPI (`mpirun`) for parallel jobs.

The installer reports anything missing and suggests the package to install.

## Installation

```bash
git clone https://github.com/Prussian0espresso/orca-bot.git
cd orca-bot
bash install.sh
```

**ORCA Queue** then appears in the application menu and on the desktop. The setup window opens on first
launch:

1. In Telegram, open **@BotFather**, send `/newbot` and copy the token.
2. Send `/start` to your new bot and press **Detect**: the chat id is filled in automatically.
3. The ORCA path is usually detected; otherwise press **Browse…** and select the `orca` executable.
4. Choose the interface language.

**Every computer needs its own bot.** Telegram delivers updates of one bot to a single running instance
only, so a shared bot would receive commands on one machine at random. The bot warns about this.

By default a job uses all physical cores and about 75% of RAM. Change this with `/set nprocs 8` and
`/set maxcore 2000`.

**Update:** `git pull && bash install.sh`.

## Desktop window

- **Queue**: all `.inp` files of the folder. ↑ ↓ change the order; **Exclude / include** skips a file;
  **Recompute** queues a finished job again (the old `.out` is renamed). Double-click opens a file.
- **Adding files**: drag `.inp` or `.xyz` files into the window or press **Add files**. Inputs join the
  queue at once; for `.xyz` files a dialog asks for the job type, method, charge and multiplicity.
- **Sidebar**: a preview of the current structure (from the `.xyz` that ORCA writes during an optimisation,
  or of the selected row) and live system load.
- **Start / Skip / Stop** control the queue; the same is available in Telegram.

## Telegram commands

`/help` in the chat lists everything. The main commands:

| Command | Action |
|---|---|
| `/run`, `/stop`, `/skip` | start or stop the queue, skip the current job |
| `/status`, `/queue`, `/tail` | status with convergence, queue, last lines of `.out` |
| `/gen optfreq r2SCAN-3c 0 1 solv=toluene` | create inputs from all `.xyz` files in the folder |
| `/results [e\|csv]` | energy table |
| `/set [key value]` | settings: method, basis, pauses, quiet hours, restarts, language |
| `/sys`, `/version` | system resources, bot version |

## Configuration

Launch settings are stored in `~/.config/orca-bot/orca_bot.env` (mode 600). The setup window writes them;
manual editing works too:

| Variable | Meaning |
|---|---|
| `ORCA_BOT_TOKEN` | bot token from @BotFather |
| `ORCA_BOT_CHAT_ID` | chat allowed to send commands |
| `ORCA_BOT_USERS` | comma-separated user ids allowed to send commands (required for a group) |
| `ORCA_BOT_LANG` | `en`, `ru` or `uk` (default: system locale) |
| `ORCA_PATH` | path to `orca` if it is not detected |
| `MACHINE_NAME` | computer name in messages (default: hostname) |
| `ORCA_MPI_ARGS` | arguments passed to mpirun (default: `--oversubscribe`) |
| `MIN_FREE_GB` | warn when free disk space drops below this (default: 2) |

Calculation defaults (method, basis, cores, pauses, quiet hours…) are changed from the chat with `/set`.

## Security

The bot manages files and processes on your computer, therefore:

- **Never publish or share `orca_bot.env`**: it contains the token, and the token gives control of the bot.
  If it leaks, issue a new one with @BotFather → `/revoke`.
- Commands are accepted only from `ORCA_BOT_CHAT_ID`. In a private chat that is you alone. In a group, only
  the people listed in `ORCA_BOT_USERS` are obeyed; with an empty list the bot ignores the group.
- A file sent to the chat is saved in the current folder; an existing file is overwritten only after
  confirmation.
- The bot runs with your user rights and never needs `sudo`.

## Bot picture

Telegram does not let a bot change its own profile picture. Set it once: @BotFather → `/setuserpic` → choose
the bot → send `orca-bot-avatar.png` from this folder. The bot sets its name and description itself; turn
this off with `/set botprofile off`.

## Reference

| Task | How |
|---|---|
| Open the setup window | right-click the launcher → **Setup**, or `orca-bot --setup` |
| Run headless with autostart after reboot | `bash install.sh --service` |
| Uninstall | `bash install.sh --uninstall` (including settings: `--purge`) |
| Log | **Log** button in the window, or `~/.local/state/orca-bot/bot.log` |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q          # tests
.venv/bin/ruff check .       # linter
python3 tools/i18n_keys.py   # translation coverage
```

The tests use neither the real settings nor the network.

**Translations.** Interface strings are written in English in the code and wrapped in `tr()` (or `N_()` for
module-level constants). The translations live in `locales/<lang>.json`, keyed by the English text. After
changing strings, run `python3 tools/i18n_keys.py --update`; it adds new keys with empty values and removes
stale ones. Then fill in the empty values. A new language needs a new JSON file and an entry in `LANGS` in
`orca_bot.py`.

Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[The Unlicense](LICENSE): the code is in the public domain.
