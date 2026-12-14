#!/bin/zsh
# Doble clic para abrir el detector
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "Instalando por primera vez (unos minutos)…"
  python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt || exit 1
fi
(sleep 2; open http://localhost:5055) &
.venv/bin/python app.py
