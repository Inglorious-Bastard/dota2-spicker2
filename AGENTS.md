# Repository Guidelines

## Project Structure & Module Organization

- `main.py` launches the PySide6 desktop scanner. Scanner logic lives in `dota_scanner/`, including external API clients, the scan pipeline, worker pooling, and JSON and SQLite storage. Qt windows, dialogs, table models, and the coordinator live in `dota_scanner/ui/`.
- The React/Vite frontend starts in `src/main.tsx`. Its main component and stylesheet are `src/App.tsx` and `src/index.css`. Static assets live in `public/assets/`.
- Python tests live in `tests/` and cover core logic, the pipeline and worker pool, and the desktop GUI.

## Build, Test, and Development Commands

Run commands from the repository root.

- `python -m pip install -r requirements.txt` installs the desktop dependencies in your Python environment.
- `python main.py` starts the desktop application.
- `python -m unittest discover -s tests` runs the Python suite.
- `npm install` installs frontend dependencies. `npm run dev` starts Vite on port 3000.
- `npm run lint` runs the TypeScript compiler without emitting files. `npm run build` builds the frontend into `dist/`, and `npm run preview` serves that build locally.

## Coding Style & Naming Conventions

Use four-space indentation in Python, `snake_case` for functions and modules, and `PascalCase` for classes. Follow existing type annotations when extending interfaces. Use two-space indentation in TypeScript and JSX, with `PascalCase` for React components and `camelCase` for local variables and functions.

## Testing Guidelines

Use standard-library `unittest` with `test_*.py` files and `test_*` methods. Mock external API calls and use temporary paths for storage tests. GUI tests set Qt to offscreen mode. There is no configured coverage threshold or frontend test script.

## Commit & Pull Request Guidelines

Follow recent commit subjects such as `fix: improve error handling` or `feat(pool): support concurrent workers`. Use a short, imperative summary. In pull requests, describe the behavior change and verification performed, link related issues when available, and include screenshots for visible UI changes.

## Local Configuration

Use `.env.example` as the template for local API credentials. Keep credentials, local configuration, cache databases, and logs out of commits.
