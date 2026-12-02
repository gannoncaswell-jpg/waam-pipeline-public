# WAAM Planning Server — Fred

Fred is planning and experiment-record software for Wire Arc Additive Manufacturing (WAAM). It runs a browser workbench for slicing, toolpath preview, clearance checks, substrate registration, saved builds, run records, thermal evidence, and Weld Data Log exports.

This repository is a **snapshot**, prepared on December 1, 2026. It contains the Python package, browser assets, SQL schema migrations, branding, minimal setup documentation, and dependency metadata. It is released under the GNU Affero General Public License, version 3; see [License](#license).

## What is in this snapshot

- Source comments and Python docstrings have been stripped, including comments in embedded browser code. Required third-party license notices remain.
- Command-line help and generated robot-job metadata remain with generic wording.
- This is a single-commit snapshot with an independent history.
- Nominal robot models, machine-format rules, and nominal cell geometry remain because the algorithms depend on them. The public geometry interface uses `PLATTER_DIMENSIONS`, `work_platter`, and the `rectangular` platter option; separately supplied geometry adapters must use those names.

## What is excluded

This snapshot omits private project history, internal working documents, tests, vendor manuals, controller dumps, saved experiments, account files, credentials, site calibration files, robot and cell meshes, cell-side services, and the workbench typeface (IBM Plex Sans), anything that could be conceived as proprietary or intellectual property of another party. It is not a configured installation and is not a drop-in update for an existing server.

This snapshot is **not a standalone runnable demo**. Server startup builds cell display assets from omitted site files, starting with `hardware/cell_models/cell_models.py` and its geometry dependencies. The `--no-cell` flag does not skip that startup requirement, and rendered pages expect the omitted typeface. Building a wheel and importing the package succeed; starting the server or rendering pages without those files does not.

## Install and setup

Fred requires Python 3.10 or newer. Inside a virtual environment or on a standalone Linux server capable of running Python 3.10. 3.10 was chosen only because it had the necessary wheels to run the currently available version of pybullet :

```sh
pip install -e .
```

Optional dependency groups in `pyproject.toml` add features such as solid fill (`fill`), PDF packets (`packets`), passkeys (`passkeys`), OCR (`ocr`), desktop release signature verification (`release`), GPU thermal simulation (`thermal-gpu`), and CAD geometry import (`cad`). Installing an extra does not configure external services or system tools.

Once the separately supplied site assets are in place, see [SETUP.md](SETUP.md) for starting the server, configuring authentication, running a reverse proxy, and exposing Fred on a Tailscale tailnet. Do not infer hardware readiness from the server starting.

## Layout

- `src/waam_pipeline/server.py`, `studio*.py`, and `studio*.js`: server and browser workbench.
- `src/waam_pipeline/slicer.py`, `toolpath.py`, `clearance.py`, and `emit.py`: slicing, paths, clearance checks, and robot output.
- `src/waam_pipeline/run_*.py` and `execution_evidence.py`: saved records, attempt selection, and recorded figures.
- `src/waam_pipeline/weld_data_log.py`: Weld Data Log export.
- `src/waam_pipeline/thermal_*.py`, `interpass_camera.py`, and `reference_monitor*.py`: thermal calibration, camera evidence, and reference monitoring.
- `src/waam_pipeline/touch_*.py` and `width_*.py`: touch-height reports and width records.
- `src/waam_pipeline/sql/` and `src/waam_pipeline/brand/`: SQL migrations and packaged display assets.
- `SETUP.md`: minimal server, reverse-proxy, and tailnet setup guide.
- `tools/refresh_snapshot.py` and `tools/check_public_release.py`: stdlib scripts to sync a pre-reviewed export and verify the public tree against `public-source-manifest.json`.

Run `python tools/check_public_release.py` before publishing any refresh. Matching the manifest checks integrity; it does not replace a content review.

## Contributing

Pull requests are welcome. Each author signs the [Contributor License Agreement](CLA.md) once by commenting on the pull request; the CLA check blocks merge until every commit author has signed. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Copyright (C) 2026 Gannon Caswell.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License, version 3, as published by the Free Software Foundation. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See `LICENSE` for the full text.

## Third-party software

Fred builds on open-source software written by others. Each stays under its own license and belongs to its own authors.

- Included in this repository: three.js r180 (MIT, copyright three.js authors), with source comments removed except its license notice, in `src/waam_pipeline/_vendor/` with its license file.
- Required at run time: NumPy (BSD-3-Clause), Matplotlib (Matplotlib license), and trimesh (MIT).
- Used by optional features: psycopg (LGPL-3.0), ReportLab (BSD), segno (BSD), Pillow (MIT-CMU), OpenCV (Apache-2.0), pypdfium2 (Apache-2.0 or BSD-3-Clause), py_webauthn (BSD-3-Clause), cryptography (Apache-2.0 or BSD-3-Clause), pyclipper (MIT) with the Clipper library (BSL-1.0), PyOpenCL (MIT), CadQuery (Apache-2.0), and VTK (BSD-3-Clause).
- The workbench typeface is IBM Plex Sans (SIL Open Font License 1.1). It is not included in this snapshot.

Apart from three.js, these packages are installed separately and are not redistributed here.
