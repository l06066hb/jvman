# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.14] - 2026-11-20

### Added
- Update check now queries both Gitee and GitHub and picks the source with the highest version, so a lagging mirror can no longer hide a new release
- Update package resolution reads the `release.json` asset from the release to get the exact filename, size and SHA-256
- JDK version status hints (checking / available / offline)
- Download progress supports an "unknown size" state instead of staying at 0% when the server omits Content-Length

### Changed
- Update packages are downloaded on a background thread, so the UI no longer freezes on large files
- Cancelling a download now finishes silently instead of showing a "download failed" dialog
- JDK download link resolution is cached; switching versions or retrying after cancel no longer re-probes every mirror
- Config writes are locked and atomically replaced, so the check thread and the UI no longer conflict
- Build scripts no longer abort when a file is locked by another process

### Fixed
- Fixed the startup update notification sometimes being swallowed and never shown
- Fixed the "check every 24 hours" interval being treated as hours
- Fixed `api.github.com` being rejected by URL validation, which disabled the GitHub update source
- Fixed macOS update packages always returning 404 (now falls back to the dmg when that is all the release ships)
- Fixed update packages being reported as incomplete when the server sends no Content-Length
- Fixed retry being rejected right after cancelling a download, and two downloads overwriting each other's temporary file
- Fixed clicking "Download" again after a failure doing nothing
- Fixed a potential crash when quitting while a download thread is still running
- Fixed Temurin link resolution failing because the Adoptium API only accepts major versions
- Fixed Amazon Corretto download URLs being assembled incorrectly (missing filename, OS and architecture swapped)
- Fixed JDK link probing timing out too early (5s), which failed on any slow network
- Fixed cancelling a JDK download only taking effect after link resolution finished
- Fixed duplicated error text (`Download failed: Download failed: ...`)

## [1.0.13] - 2026-08-01

### Added
- Language selection dialog on first launch (中文/English)
- Automatic system language detection (QLocale / locale / env vars, cross-platform)
- Re-guide language selection when config file is corrupted

### Changed
- Default language is now auto-detected from system language instead of hardcoded Chinese
- Synchronize i18n_manager before creating the main window to ensure all tabs render in the user's chosen language
- Language detection prioritizes QLocale.system() to avoid deprecated locale.getdefaultlocale() (Python 3.11+)

### Fixed
- Fixed critical crash on Windows when clicking Settings tab (variable shadowing translation function)
- Fixed crash on macOS/Linux when .profile does not exist
- Fixed env preview error handler overwriting already-updated UI values
- Fixed language fallback hardcoded to zh_CN, bypassing system language detection
- Fixed config corruption not marking first launch, skipping language dialog
- Fixed multiple variable shadowing translation function across codebase

## [1.0.12] - 2026-05-02

 ### Added
- CI now includes native macOS Apple Silicon (M series) builds (macos-14 runner)
- CI now includes Linux ARM64 builds (ubuntu-24.04-arm runner)
- Build artifact filenames now include architecture suffixes to distinguish Intel/ARM versions
- Auto-update module now detects host architecture and automatically downloads the corresponding arch installer/portable package

### Changed
- Build toolchain Python version upgraded from 3.8 to 3.11 (3.8 does not support native Apple Silicon)
- DEB package Architecture field changed from hardcoded `amd64` to dynamically generated based on build architecture
- Workflow actions upgraded: checkout@v4, setup-python@v5, action-gh-release@v2

### Fixed
- Fixed bug where `.deb` file could not be found in the Linux build release directory (incorrect filename lookup path in `scripts/build.py`)
- Fixed misleading "portable artifact not found" warning during macOS builds

## [1.0.11] - 2025-02-16

### Added
- Added native macOS menu bar support
- Added macOS Dock menu support
- Added standard application shortcut key support
- Added internationalization support for window management

### Changed
- Optimized window behavior on macOS platform
- Improved tray icon interaction
- Enhanced application menu structure
- Improved window show/hide logic

### Fixed
- Fixed duplicate tray menu display issue on macOS
- Fixed window activation state management
- Fixed Dock icon click response issue
- Fixed window state synchronization issue

### Improved
- macOS platform compatibility
- Application menu experience
- Window management mechanism
- User interaction smoothness

## [1.0.10] - 2025-02-15

### Added
- Added official API support for Microsoft OpenJDK
- Added diff comparison for environment variable backup content
- Added formatted display for backup content
- Added copy functionality for backup content
- Added more internationalization support and translation improvements

### Changed
- Optimized Microsoft OpenJDK version fetching logic
- Improved environment variable backup presentation
- Enhanced backup content comparison interface
- Improved internationalization text organization
- Optimized button and label style consistency

### Fixed
- Fixed Microsoft OpenJDK version list fetch failure
- Fixed environment variable backup content display formatting
- Fixed difference display issues in backup comparison
- Fixed non-internationalized interface text issues
- Fixed text not updating after language switch

### Improved
- JDK version fetching stability
- Backup management feature user experience
- Internationalization support completeness
- Interface interaction smoothness
- Error notification friendliness

## [1.0.9] - 2025-02-09

### Added
- Added environment variable backup management functionality
- Added backup creation, restoration, and viewing features
- Added support for automatic and manual backups
- Added backup limits and automatic cleanup mechanism
- Added backup content comparison and preview features
- Added internationalization support for common operation buttons

### Changed
- Optimized environment variable settings interface layout
- Improved backup management user interaction experience
- Enhanced backup list display method
- Improved backup content presentation format
- Optimized internationalization text organization
- Enhanced common button styles and interactions

### Fixed
- Fixed environment variable setting permission issues
- Fixed symlink creation issues on macOS
- Fixed environment variable update issues on Linux
- Fixed version switching issues on Windows
- Fixed missing internationalization text issues
- Fixed status not updating after backup restoration

### Improved
- Environment variable management stability
- Cross-platform compatibility support
- User interface interaction experience
- Error handling and notification mechanism
- Internationalization support completeness
- Configuration file management mechanism

## [1.0.8] - 2025-02-04

### Added
- Added complete support for Microsoft OpenJDK
- Added detailed descriptions of JDK version features
- Added vendor-specific features and support policy descriptions
- Added LTS/STS version identification
- Added internationalization support for version information
- Added style optimization for version details

### Changed
- Optimized JDK version information display
- Improved version feature presentation
- Enhanced vendor information organization
- Improved version information caching mechanism
- Optimized internationalization text management
- Enhanced version detection stability

### Fixed
- Fixed Microsoft OpenJDK version fetch failure
- Fixed incomplete version information display
- Fixed missing translation texts
- Fixed information update after version switch
- Fixed feature description formatting errors
- Fixed display issues during language switching

### Improved
- JDK version management stability
- Version information presentation
- Internationalization support completeness
- User interface interaction experience
- Error handling reliability
- Version detection performance

## [1.0.7] - 2025-02-02

### Fixed
- Fixed `--add-data` parameter format error on Windows platform
- Fixed missing `.app` directory issue during macOS builds
- Fixed permissions and path issues when creating DMG files on macOS
- Fixed SSH authentication issues when syncing to Gitee
- Fixed cross-platform resource file path compatibility issues
- Fixed hidden imports issue in PyInstaller packaging

### Changed
- Optimized error handling and logging in build scripts
- Improved macOS platform build process with waiting mechanism
- Enhanced GitHub Actions configuration with more secure authentication
- Optimized CI/CD workflow triggers and execution order
- Improved multi-platform build resource management
- Optimized build artifact directory structure and naming conventions
- Enhanced version release and sync automation process

### Added
- Added detailed GitHub CI/CD workflow guide documentation
- Added detailed logging and status checks during build process
- Added complete support for DMG creation on macOS
- Added automatic synchronization of GitHub Releases to Gitee
- Added build artifact hash verification mechanism
- Added build environment automatic check and dependency installation
- Added parallel execution support for cross-platform builds

### Documentation
- Added CI/CD configuration explanations and best practices
- Added detailed key configuration and security recommendations
- Added automated build and release process documentation
- Added troubleshooting guide for common issues

### Security
- Enhanced GitHub Actions permission control
- Improved key management and usage security
- Optimized security checks during build process
- Added build artifact integrity verification

## [1.0.6] - 2025-01-06

### Added
- Optimized help documentation and internationalization support
- Improved IDE configuration guide content
- Enhanced Chinese and English translation quality
- Unified resource directory structure design
- Optimized portable and installer version resource management
- Improved symlink path settings and management mechanism
- Enhanced environment variable application and sync logic

### Changed
- Optimized documentation search functionality
- Improved documentation display style
- Unified Chinese and English text style
- Improved build script resource handling logic
- Optimized icon and resource file organization
- Enhanced environment variable settings interface interaction
- Optimized symlink path storage and reading methods

### Fixed
- Fixed internationalization switching issues
- Optimized documentation content formatting
- Fixed resource duplication in portable and installer versions
- Fixed post-build directory structure issues
- Fixed resource file path reference issues
- Fixed environment variable application status sync issues
- Fixed symlink path setting permission issues

### Improved
- Build system resource management mechanism
- Installation package resource organization
- Portable version resource directory layout
- Resource file access efficiency
- Build script maintainability
- Environment variable setting reliability and stability
- Cross-platform compatibility of symlink paths

[1.0.12]: https://github.com/l06066hb/jvman/releases/tag/v1.0.12
[1.0.11]: https://github.com/l06066hb/jvman/releases/tag/v1.0.11
[1.0.10]: https://github.com/l06066hb/jvman/releases/tag/v1.0.10
[1.0.9]: https://github.com/l06066hb/jvman/releases/tag/v1.0.9
[1.0.8]: https://github.com/l06066hb/jvman/releases/tag/v1.0.8
[1.0.7]: https://github.com/l06066hb/jvman/releases/tag/v1.0.7
[1.0.6]: https://github.com/l06066hb/jvman/releases/tag/v1.0.6
[1.0.5]: https://github.com/l06066hb/jvman/releases/tag/v1.0.5
[1.0.4]: https://github.com/l06066hb/jvman/releases/tag/v1.0.4
[1.0.3]: https://github.com/l06066hb/jvman/releases/tag/v1.0.3
[1.0.2]: https://github.com/l06066hb/jvman/releases/tag/v1.0.2
[1.0.1]: https://github.com/l06066hb/jvman/releases/tag/v1.0.1
[1.0.0]: https://github.com/l06066hb/jvman/releases/tag/v1.0.0
