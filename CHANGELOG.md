# Changelog

## 1.0.1 — 2026-12-01

- **Imaginary-frequency restart.** Reading the `.hess` file no longer fails with
  `invalid literal for int() with base 10: '#'`: ORCA's comment lines after `$normal_modes` are now skipped,
  so the displaced-geometry restart is created again.

## 1.0.0 — 2026-11-21

First public release.

- **Name and style.** The program is now called ORCA Queue. The anime persona is gone: no kaomoji,
  no playful phrases, no pictures from nekos.best, no `/pic` command, no `pics`, `style` and `picstags`
  settings. Messages are short and technical. New icon and bot avatar.
- **Languages.** The interface is available in English, Russian and Ukrainian. Choose the language in the
  setup window, with `/set lang en|ru|uk` or with `ORCA_BOT_LANG`; the default follows the system locale.
  Translations live in `locales/*.json`, and `tools/i18n_keys.py` checks their coverage.
- **Desktop window.** Redesigned with a restrained light theme. The sidebar shows a preview of the current
  structure and live system load; the current job is shown in its own panel.
- **Molecule rendering.** Molecules are rotated to their principal axes and fill the frame, both in the
  window and in Telegram.
- **Access control.** In a group, commands are accepted only from users listed in `ORCA_BOT_USERS`; the setup
  window fills in this list when it detects a group. Inline buttons also check who pressed them.
- **Uploads.** A file sent to the chat no longer silently overwrites an existing file; the bot asks first.
- `/version` command and `--version` flag.
- The main file is renamed from `calc_telegram.py` to `orca_bot.py`; `install.sh` removes the old file.
- Dependency versions are pinned in `requirements.txt`, and the installer uses them.
- Tests (pytest) and continuous integration on GitHub Actions.
