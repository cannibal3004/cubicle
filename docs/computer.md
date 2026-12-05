# The bot's computer

Each bot can have a computer of its own: a sandboxed Ubuntu desktop with Chromium, a terminal and a
file manager, where it runs commands, browses the web and keeps its files. You can watch it live, take
control of it, and show it how to do things. (An admin turns the computer runtime on; see
[Installing](admin/install.md#the-computer-runtime).)

![A bot's computer](images/computer-desktop.png)

Open it with the monitor button in the chat header, or `/computer`.

## Starting and stopping

The computer starts itself the first time the bot needs it; **Start** boots it yourself. **Pause**
freezes it, **Stop** shuts it down, and **Start** brings it back with its files, home directory and
installed packages. **Reset** starts over: it wipes the home directory and the installed packages and
keeps `/workspace`.

What persists:

- `/workspace`: the bot's own files and projects.
- The home directory: virtual environments, npm and cargo installs, browser profile, dotfiles.
- The packages the bot installed with `computer_install_packages` (it asks first; the shell has no sudo).

`/tmp` is wiped at every start. `/shared` is the [shared folder](files.md#the-shared-folder).

## Watching and taking control

The **Display** tab shows the desktop live. **Take control** lets your mouse and keyboard through,
while the bot's clicks and typing are held (it can still take screenshots); **Hand back to bot**
returns it. **Maximize** fills the window with the desktop.

A bot can ask you to take over when it needs a human (a sign-in, a CAPTCHA, a check): a card appears in
the chat and on the computer page, and when you hand control back the message box is ready with a note
telling it to carry on.

The computer has internet access. Do not sign in to anything there you would not type into a shared
machine.

## Files

![The Files tab](images/computer-files.png)

The **Files** tab browses the computer's `/workspace` and the shared folder: open, preview, download,
upload, make folders and delete. A [project's](projects.md) **Files** button opens its folder here.

A bot keeps track of the files it reads and writes (in `/workspace`, its home and `/shared`). When one
changes under it, by a command it ran, by you, or in another conversation, it is told with its next
step, with the changed lines for a small text file. It will not replace a file whole that changed
since it last read it until it reads it again (or says it means to), so an edit of yours is not lost
to a bot's older copy.

A bot can also look at a picture in its files with `view_image`: an image (PNG, JPEG, GIF, WebP,
BMP, TIFF, SVG, HEIC and the like) or a page of a PDF, which it sees with that step, scaled to at most
1568 pixels on its long side. Where the computer's folders are on Cubicle's own disk (the `bind`
workspace mode) the picture is read from there, even while the computer is stopped; otherwise the
computer converts it (computers started before runtime 2.17.0 need a stop and start first). A model
that cannot see images is told so instead.

## Server folders

An admin can give one of their own bots folders from the server, such as a media library or a
backup share. A server folder shows up in the bot's computer at `/mnt/<name>`, and its file tools
and terminal both reach it. Set them in the bot's settings under **Server folders**.

- **What the server allows:** only folders listed in `COMPUTER_MOUNT_ROOTS` in the server's `.env`
  (comma-separated host paths, such as `/mnt/user/media,/mnt/user/backups`), or a folder inside
  one. Changing that list takes a shell on the server. `/` is never allowed.
- **Who sets them:** an admin, on a bot they own. A bot, Cubie, and a teammate on a shared bot
  can't. A bot shared with others carries its folders: anyone it's shared with can reach them
  through it, and its **Sharing** section says so.
- **Read-only by default:** nothing in a read-only folder can be changed from the computer. In a
  writable one, every `write_file` and `edit_file` asks you first, whatever the bot's trusted tools
  or auto-approval say. Terminal commands follow the bot's usual approval rules.
- **When they apply:** Docker adds folders only when a computer starts. After a change the
  settings page offers to restart a running computer. A folder that no longer fits the allowed
  list, or a bot whose owner is no longer an admin, gets none at the next start.
- **What the bot sends on:** everything a bot reads goes to its model. Keep secrets (`.env` files,
  keys) out of folders you give it, or use a local model.

Files the bot writes in a writable folder belong to user 1001 (the computer's user). Changes made
there by others are not reported to the bot the way changes in `/workspace` are. A folder that does
not exist on the server stops the computer from starting, with a message naming it. Needs runtime
2.18.0 for the file tools; on an older runtime only the terminal reaches the folders.

## Activity

The **Activity** tab shows the computer's state: whether it is running, who has control, its screen
size, the last operation, the page its browser is on, and the packages installed. What the bot did is in
its replies' [tool steps](chat.md#a-reply) and the [audit trail](approvals.md#the-audit-trail).

## Background jobs

A bot can start a long command (a big copy, a build, a scan) as a **background job**: the command runs
on in the computer while the bot carries on, and you can keep talking to it. When the job ends, the
conversation it was started from gets a message with its exit code, how long it ran and the end of its
output, marked **background job ended**. If the bot is idle that starts a reply at once; if it is in
the middle of one, the message waits for that reply to end. Several jobs that end together arrive as
one message. A job that never exits on its own (a server) is started without this.

## Web previews

When a bot runs a web server in its computer (a page or game it built, a dashboard, a small app), it
can show it to you with `computer_preview`. A card appears in the chat, marked **web preview**:
**Open** puts the page in a new tab, and **Show here** shows it in the chat, with buttons to reload it
and to go full screen.

- **The address** is a temporary one on Cubicle's own address, like `/api/preview/<id>/`, so it works
  however you reach Cubicle, with no DNS or proxy changes. It lasts 8 hours unless the bot asks for
  longer (up to 72), until the bot closes it, or while its computer is stopped.
- **Who can open it:** anyone who can use the bot, its owner and teammates it is shared with, once
  signed in to Cubicle.
- **Sandboxed:** the page runs with an origin of its own, so it cannot use your Cubicle session.
  It has no cookies or lasting browser storage: saving to `localStorage` works until the page is
  reloaded.
- **Relative addresses:** the app is served under the preview's path, so a page has to load its
  files and call its APIs by relative URLs (`./app.js`, not `/app.js`). The bot is told when one
  will not load. An app that can be told where it lives (a base path) can be opened with that
  path kept instead.

A server that listens only on `localhost` works too. Computers started before runtime 2.15.0 need a
server listening on `0.0.0.0` until they are stopped and started again.

## Checking scripts

When a bot saves a shell script (`.sh`, `.bash`, or a file starting with a shell `#!` line), a Python
file or a PowerShell one (`.ps1`, `.psm1`, `.psd1`) with its file tools, the computer checks it on the
spot: shell with [ShellCheck](https://www.shellcheck.net), Python with
[Ruff](https://docs.astral.sh/ruff/) for real errors (syntax errors, undefined names), and PowerShell
with [PSScriptAnalyzer](https://learn.microsoft.com/powershell/utility-modules/psscriptanalyzer/overview)
for syntax errors and a few rules that catch real bugs (variables set and never used, `$null` on the
wrong side of a comparison, empty `catch` blocks, passwords as plain text). Problems come back with the
save, so the bot fixes the script before running it; style notes are left out, and nothing is ever
refused. A PowerShell check takes about a second. All three tools are installed in the computer for the
bot to run itself too, along with PowerShell 7 (`pwsh`).

## Showing the bot how

**Show the bot** gives you control and records what you do in the computer's browser. Do the task
once, then press the button again: it hands the desktop back and sends the steps, with a few frames, to
the bot in the chat. The bot writes them up as a [skill](skills.md) of its own (a short how-to in its
settings, under Notes & skills). Before a task the skill covers, the bot reads it and follows it.

## One computer, many conversations

A bot's conversations share its computer. When one conversation is running something that changes the
computer, another conversation's change waits its turn, and its step says what it is waiting for.
