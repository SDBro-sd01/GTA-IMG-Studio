# GTA IMG Studio

### Advanced IMG Archive Manager for GTA III, GTA Vice City & GTA San Andreas

GTA IMG Studio is a desktop application developed to manage Grand Theft Auto IMG archives through a modern and user-friendly graphical interface.

The application supports multiple IMG archive formats and provides essential tools for importing, exporting, organizing, modifying, and analyzing archive contents.

It is designed to make IMG archive management easier, more organized, and safer through automatic backups, detailed file information, and an integrated activity logging system.

## About This Project

This is an independently developed personal software project, created out of my own interest in software development and Grand Theft Auto game file management.

It was not developed as a university assignment or academic research project. I developed it independently as a practical tool while exploring software engineering, file structures, archive handling, and desktop application development.

## Current Features

### IMG Archive Management
- Open one or multiple IMG archives.
- Support for GTA III / GTA Vice City V1 archives (.img + .dir).
- Support for GTA San Andreas V2 (VER2) archives.
- Create new empty IMG archives.
- Display archive contents in an organized explorer-style interface.
- Browse files using categorized file-type folders.

### File Operations
- Import new files into IMG archives.
- Replace existing files.
- Export selected files.
- Export all archive contents.
- Delete selected files.
- Rename archive entries.
- Rebuild and optimize IMG archives.
- Drag-and-drop file importing and exporting.
- Copy selected file names to the clipboard.

### File Analysis & Information
- Detailed archive information and statistics.
- File type identification and filtering.
- File size and metadata inspection.
- Duplicate file name detection.
- Detection of invalid archive entry locations.
- Hexadecimal file inspection.
- DFF model information analysis.
- DFF geometry statistics and texture reference inspection.
- TXD texture information and supported texture previews.
- COL collision data inspection.

### Backup & Recovery
- Automatic full archive backups before modifications.
- Configurable automatic backup settings.
- Manual archive backups.
- Backup Manager with restore functionality.
- Backup deletion and folder management.
- Pre-restore backup protection.

### User Interface & Performance
- Modern dark-themed graphical interface.
- Search and file-type filtering.
- Multiple archive handling.
- Progress indicators for long-running operations.
- Background task processing.
- Operation cancellation support.
- Integrated Activity Log.
- Application log files.
- Configurable export settings.

## Technologies Used
- Python 3.9+
- PySide6
- Qt Widgets
- Qt SVG
- NumPy (Optional)
- Numba (Optional)
- Python Standard Libraries

### Performance Enhancements

NumPy and Numba can be installed as optional dependencies to accelerate supported texture decoding operations.

## Installation

Make sure Python 3.9 or newer is installed.

Install the main dependency:

    pip install PySide6

Optional performance dependencies:

    pip install numpy numba

## Running the Application

    python "gta_img_studio (1).py"

## Future Enhancements

This project is continuously evolving. I plan to introduce additional features and technologies in future versions.

Potential improvements include:

- Expanded archive format validation and diagnostics.
- More advanced archive comparison tools.
- Additional texture preview and analysis capabilities.
- Improved file recovery and archive integrity checking.
- Enhanced bulk file management operations.
- Further performance optimizations.
- Additional customization and interface improvements.
- More advanced backup and restoration options.

These features are planned for future development and are not necessarily available in the current version.

## Disclaimer

This is an independent community-developed tool. It is not affiliated with, endorsed by, or officially connected to Rockstar Games or Take-Two Interactive.

Always keep separate backups of important game archives before modifying them.
