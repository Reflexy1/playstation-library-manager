# Development progress

The PS3-only portable release is complete. PLM supports game and DLC catalogs, automatic RAP handling for authorized licenses, official PSN updates, local imports, and PKG extraction and patch installation without RPCS3.

## Verification

- LittleBigPlanet (`NPUA80472`) was downloaded from scratch and updated from `01.27` through `01.28` to `01.30` in the Windows executable. The installed `PARAM.SFO`, authorized 16-byte RAP, and hashes of `EBOOT.BIN` and `patch.sdat` were checked.
- The patch workflow was repeated with a storage path containing `..` to verify path normalization.
- The portable ZIP and the packaged game and DLC workflows were tested on Windows 11. The shared ZIP contains catalog metadata with license data removed.

## Known limits

- Use a compatible emulator or PC port for the installed game folder. Some ports require a specific edition or version.
- Encrypted paid EDAT files and NPDRM executables retain their original protection. Your emulator or port may require your authorized license.
- Compressed SDAT files are preserved as-is.
