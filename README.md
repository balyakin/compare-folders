# Two Copies

**English** · [Русский](README.ru.md)

**Verify both photo backups in one pass.** Choose the folder from your camera card and two backup folders. Two Copies shows which Canon CR3 and JPEG files made it to each backup, even if you moved or renamed them.

[![Python 3.12](docs/assets/badge-python.svg)](https://www.python.org/downloads/)
[![Tk 8.6](docs/assets/badge-tk.svg)](https://docs.python.org/3/library/tkinter.html)
[![Windows 11 x64](docs/assets/badge-windows.svg)](#build-for-windows)
[![Tests](https://github.com/balyakin/compare-folders/actions/workflows/tests.yml/badge.svg)](https://github.com/balyakin/compare-folders/actions/workflows/tests.yml)

[Quick start](#quick-start) · [Reading the results](#reading-the-results) · [HTML reports](#html-reports) · [MIT license](LICENSE.md)

![Two Copies showing a missing JPEG in Copy 1, a missing RAW in Copy 2 and a renamed RAW at original.CR3](docs/assets/screenshot-en.png)

*For `IMG_0002`, Copy 1 has two RAW files but no JPEG. Copy 2 has two JPEGs but no RAW. For `IMG_0003`, the RAW matches the file named `original.CR3`, and a different file now occupies its old path.*

## Quick start

Run Two Copies from the project folder with **Python 3.12** and **Tk 8.6**. The app uses only the Python standard library. It works offline and leaves all three folders untouched.

**Windows 11 x64**

```powershell
py -3.12 -m tkinter
py -3.12 app.py
```

**Linux**

```bash
python3 -m tkinter
python3 app.py
```

Close the Tk test window before running the second command. On Ubuntu or Debian, install Tk with `sudo apt install python3-tk` if needed.

### Check a shoot

1. Pause transfers and edits. Choose three separate folders on local or removable drives. None can be inside another.
2. Select the **source** with `Alt+1`, **Copy 1** with `Alt+2` and **Copy 2** with `Alt+3`.
3. Press `F5` or `Ctrl+Enter` to check both copies. Press `Esc` to cancel.
4. Select a frame and press `Enter` to see the source files, every matching path and any warnings. Frames with missing or unverified files appear first.
5. Press `Ctrl+S` to save a report outside the three folders. After correcting any issues, press `F5` for a fresh scan.

<details>
<summary>Controls in the Russian desktop interface</summary>

The app and its HTML reports use Russian. The screenshot above shows the controls in English.

| Control | Label in the app |
| --- | --- |
| Source, Copy 1, Copy 2 | Источник, Копия 1, Копия 2 |
| Check both copies / Check again | Проверить обе копии / Проверить заново |
| Show only frames with issues | Только с замечаниями |
| Save HTML | Сохранить HTML… |
| Cancel | Отменить |

</details>

## Reading the results

Each frame gets **four checks**. Both the RAW and the JPEG must be present in each backup. Extra copies on one drive cannot fill a gap on the other.

| Result | What it means |
| --- | --- |
| **Found** | At least one file matches the source file by size and SHA-256. The details list every known match. |
| **No exact copy** | The scan covered the entire backup and found no match. |
| **Unverified** | A read error or a skipped item prevents a conclusion. Check the errors for that folder. |
| **Source issue** | A source file is missing, empty, ambiguous or identical in content to another source file. |

A frame can have four matches and still carry a warning. A different file may occupy the original path, or several paths may contain the same file. **Show only frames with issues** filters the table. The totals and report always cover the entire scan.

When a different file occupies the original path, the [Russian interface](docs/assets/screenshot.png) shows both modification times beside the warning. In `18.12 21:04 → 19.12 09:12`, the first time belongs to the source file and the second to the file at the original path in the backup. The frame details and HTML report show full local dates and UTC offsets. Copying can change timestamps, so Two Copies uses only size and SHA-256 to decide whether files match.

If a folder cannot be scanned completely, the app keeps confirmed matches and marks the overall result as incomplete. An inaccessible root stops the check. If the contents change between scans, Two Copies discards the result so you can run it again after transfers finish.

## How matching works

- **Source.** Two Copies scans subfolders for `.cr3`, `.jpg` and `.jpeg`, ignoring extension case. It counts other files separately, including videos, XMP sidecars and other RAW formats.
- **Pairs.** The relative path without the final extension identifies a frame. `100/IMG_7.CR3` pairs with `100/IMG_7.JPG`. A JPEG in `101/` belongs to a different frame. The folder and file stem are case-sensitive.
- **Backups.** Two Copies checks every accessible regular file, including hidden files and files without extensions. It reads each source file once in 1 MiB blocks and compares the byte count and SHA-256 of the entire nonempty file against each backup independently.
- **Original paths.** The app also checks the exact relative path, including case and extension. A match elsewhere and a conflict at the original path appear together.
- **Skipped items.** Symbolic links, junctions, other reparse points, offline placeholders, files with multiple hard links and special files appear in the scan issues. The app does not follow links.

**Check storage and image quality separately.** Two folders can share a physical drive. The app flags matching device IDs, and different IDs cannot guarantee independent storage. A matching file can still contain a damaged photo. Two Copies does not decode RAW files, inspect EXIF or verify edits.

## HTML reports

Save a self-contained, printable report in an existing folder outside the three scanned trees. The report includes the completion time, folder names, relative paths, results for every frame, modification times for conflicting files and any scan errors. **Review names, paths and timestamps before sharing.** It contains no absolute paths, photos, hashes, scripts or external resources.

Two Copies saves the first report as `two-copies.html` and numbers later files to avoid overwriting anything. On POSIX systems the destination must support hard links. Each report records a completed check. The app keeps no scan history and does not monitor, copy, delete or repair files.

## Build for Windows

Run these commands in PowerShell on Windows 11 x64 from the project folder. Close each window after checking that it opens.

```powershell
py -3.12 -m tkinter
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe app.py
```

Package the entire `dist\TwoCopies` folder so the executable ships with its runtime, both guides and the license.

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --clean --onedir --windowed --name TwoCopies app.py
Copy-Item README.md dist\TwoCopies\README.md
Copy-Item README.ru.md dist\TwoCopies\README.ru.md
Copy-Item LICENSE.md dist\TwoCopies\LICENSE.md
Copy-Item docs dist\TwoCopies\docs -Recurse
Compress-Archive -Path dist\TwoCopies -DestinationPath dist\TwoCopies-win-x64.zip
```

## Tests

```bash
python3 -m unittest discover -s tests -v
xvfb-run -a -s "-screen 0 1920x1080x24" python3 -m unittest discover -s tests -v
```

The [test workflow](https://github.com/balyakin/compare-folders/actions/workflows/tests.yml) runs the full suite on Ubuntu with a virtual display. Tests use temporary folders and cover renamed files, split pairs, timestamps for conflicting files, access errors, interrupted scans, HTML escaping, report collisions and a shoot with 5,000 pairs. The junction test runs only on Windows.

See the [verification report in Russian](https://github.com/balyakin/compare-folders/blob/main/acceptance.md) for platform coverage and measurements.

## License

[MIT](LICENSE.md) · Copyright © 2026 Evgeny Balyakin
