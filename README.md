# PlayStation Library Manager

PlayStation Library Manager (PLM) is a portable Windows app for managing PS3 games and DLC. It downloads and organizes authorized PKG files, checks the PlayStation Network for official patches, and extracts and updates games directly.

## Getting started

1. Extract the entire portable ZIP and open `PlayStation Library Manager.exe`.
2. In **PS3 Library**, choose **Select Folder…** to set the storage location. The default is `Library` next to the executable.
3. Select **Games** or **DLCs**, then search by name, Title ID, or Content ID. Use the region menu to narrow the list.
4. Open **How It Works** for a guide to file sources, licenses, and the library layout. Hover over a control for a short explanation.

## Where the files come from

| File | Source |
| --- | --- |
| Game and DLC catalogs | The ZIP includes `PS3_GAMES.tsv` and `PS3_DLCS.tsv` in NoPayStation format. **Import PS3 Catalog…** adds a local catalog under `data/imported`. |
| Base game and DLC PKGs | The `PKG direct link` field in the active catalog. Use links you are authorized to access. |
| Official patch PKGs | The PlayStation Network manifest for the selected Title ID. PLM checks sizes and SHA-1 hashes when available. |
| RAP licenses | Authorized RAP data in your imported catalog, your own local RAP files, or an optional personal license repository. PLM matches licenses by Content ID and writes a 16-byte RAP alongside its PKG. |

Keep imported catalogs with license data, RAP files, and downloaded games in your private library.

## Library operations

- **Download Game** or **Download DLC** obtains the PKG and its RAP when available. A valid existing download can be reused.
- **Download and Install Updated Game** obtains the base PKG, checks for official updates, applies the patches in order, and verifies the installed version. **Download and Install DLC** extracts the add-on separately.
- **Import Local Files…** registers existing PKGs and copies your RAP files to the license folder. Use **Extract PKG and Apply Patches** or **Extract Local DLC** with packages already on disk.
- **Save RAP for Local PKG…** looks up the Content ID in a PKG and saves the matching authorized license alongside it.

| Output | Path relative to the storage folder |
| --- | --- |
| Base PKG and RAP | `PS3/Downloads/<Title ID>/` |
| Patch PKGs | `PS3/Downloads/<Title ID>/Updates/` |
| DLC PKG and RAP | `PS3/Downloads/<Title ID>/DLCs/` |
| Installed game | `PS3/Installed Games/<Title ID>/` |
| Installed DLC | `PS3/Installed DLCs/<Title ID>/<Content ID>/` |
| Imported RAP files | `PS3/Licenses/` |

Existing settings, catalogs, and library folders from earlier versions are reused in place. The log shows catalog and license sources, progress, and errors. Use a compatible emulator or PC port to run the installed content.

## Build and test

The Windows 64-bit portable package targets Windows 10 and 11 and bundles Python and Tkinter. The build and regression tests have been run on Windows 11.

```powershell
python -m pip install pyinstaller
python -B tests_smoke.py
python -B build_portable.py
```

`build_portable.bat` also installs PyInstaller and runs the build. The executable and `PlayStation_Library_Manager_Portable_Win64.zip` are generated in `dist/`. To test the executable extracted from the ZIP with local authorized TSVs, run `python -B tests_portable.py <games-tsv> <dlcs-tsv>`.
