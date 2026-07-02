# Application WFM

Application fullstack pour la planification WFM:
- Backend: FastAPI + SQLAlchemy + SQLite
- Frontend: React + Vite

## Structure

- `wfm-module/backend`: API, logique metier, base SQLite
- `wfm-module/frontend`: interface React
- `wfm-module/start.ps1`: script de demarrage backend + frontend

## Prerequis

- Windows + PowerShell
- Python 3.10+
- Node.js 18+
- npm

## Installation

### 1) Backend

```powershell
cd .\wfm-module\backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2) Frontend

```powershell
cd ..\frontend
npm install
```

## Lancer l'application (recommande)

Depuis la racine du projet:

```powershell
powershell -ExecutionPolicy Bypass -File .\wfm-module\start.ps1
```

URLs:
- Backend: http://127.0.0.1:8002
- API Docs: http://127.0.0.1:8002/docs
- Frontend: http://127.0.0.1:5173

## Si le frontend ne repond pas sur Windows

Dans certains environnements verrouilles, `npm run dev` peut etre bloque. Lance Vite avec Node directement:

```powershell
cd .\wfm-module\frontend
node .\node_modules\vite\bin\vite.js --host --port 5173
```

## Lancement manuel (optionnel)

### Backend

```powershell
cd .\wfm-module\backend
python -m uvicorn app.main:app --app-dir . --port 8002 --reload
```

### Frontend

```powershell
cd .\wfm-module\frontend
npm run dev
```

## Scripts utiles

- `kill-all-python.ps1`: arrete les processus Python
- `kill-python.bat`: alternative batch pour arreter Python

## Notes

- Le script `start.ps1` nettoie les anciens processus, demarre le backend, puis demarre le frontend.
- Si un port est deja occupe, le script tente de liberer le port avant redemarrage.
