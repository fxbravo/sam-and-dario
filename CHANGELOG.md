# Changelog

All notable changes to Sam & Dario are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Added

- The README opens with a recording of a real exchange, and shows the terminals, cross-reading and the scene in their sections (GIFs and MP4 videos in `docs/images/`).
- A `Dockerfile` to run Sam & Dario, Claude Code and Codex CLI in a container, with only Docker installed. The README explains how to build and launch it, and what the container protects.
- Docker Compose mounts the working project at `/work` and keeps both assistants' sign-ins in a named volume per project. [Compose file](compose.yaml)
- `samdario --ollama` runs Codex on a model from an Ollama server. The first launch asks for the server, the model and, if wanted, a variant with its own temperature and context; later launches can switch model with one key. The choice is kept in a personal profile, outside the project.

### Changed

- Linux and Windows (WSL) are confirmed to work: the README, the guides and the platform badge say so.
- The installation guide gives the commands to set up WSL on Windows, and a way to install without pipx, in a Python virtual environment.

## [0.1.0] - 2026-11-25

First public release.

### Added

- Claude Code (left) and Codex (right) side by side in tmux, in your project folder, with automatic relays between them until an agreement, a decision for you, or the relay limit.
- Cross-reading: before asking you to decide, each assistant reads the other's view.
- A 16-bit scene starring Dario (Claude) and Sam (Codex), with scrollable speech bubbles.
- Clickable status bar buttons, manual relays, questions for both, and agreement export to Markdown.
- One team per project: first names, a shared charter in `AGENTS.md`, and remembered answers.
- Installation as a Python package with a `samdario` command (pipx recommended).
- Guides in English and French.
