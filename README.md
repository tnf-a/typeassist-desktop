# TypeAssist Desktop

KI-Textbearbeitung für Windows direkt in jedem Textfeld, ohne Copy-Paste in einen Chatbot.

Inspiriert von der Android-App [TypeAssist](https://github.com/estiaksoyeb/TypeAssist); eigenständige Implementierung, kein Fork und nicht mit dem Original-Projekt verbunden.

- **Trigger am Textende:** `Hallo, wie gehts dir ..tre` → das ganze Textfeld wird ins Englische übersetzt und ersetzt.
- **Popup-Menü:** Text markieren → `Strg+Alt+Leertaste` oder `Strg+Mittelklick` → Aktion wählen (Maus oder Ziffer). Ohne Markierung wirkt die Aktion auf das ganze Textfeld.
- **Popup bei nicht editierbarem Text:** Markierst du z.B. Text auf einer Webseite und wählst im Menü eine Aktion, erscheint das Ergebnis in einem kleinen, editierbaren Fenster (Kopieren-Button; Esc oder Klick außerhalb schließt). Erkennung per UI Automation; einstellbar mit `popup_mode`.
- **Eigene Anweisung:** `Text ..:mach daraus eine höfliche Absage..`
- **Rückgängig:** `..undo` stellt den Originaltext wieder her (im Menü: „Letzte Ersetzung rückgängig“).
- **Abbrechen:** `Esc`, während das Overlay „⏳ …“ angezeigt wird.

## Standard-Trigger

| Trigger | Aktion |
|---|---|
| `..g` | Rechtschreibung & Grammatik korrigieren |
| `..tre` / `..trd` | Übersetzen → Englisch / Deutsch |
| `..imp` | Stil verbessern |
| `..pol` / `..cas` / `..form` | höflicher / lockerer / formell |
| `..short` | kürzen |
| `..bul` | in Stichpunkte umwandeln |
| `..mail` | Notizen als E-Mail ausformulieren |
| `..ta` | KI fragen, Antwort wird angehängt |
| `..:Anweisung..` | freie Anweisung |
| `..undo` | letzte Ersetzung rückgängig |

Alle Befehle, Prompts, Trigger und Hotkeys stehen in [config.toml](config.toml). Ein neuer Befehl ist ein weiterer `[[commands]]`-Block. Kein Trigger darf mit einem anderen beginnen (also nicht `..tr` und `..tre` gleichzeitig).

## Installation

Voraussetzung: Windows 10/11 und [Python](https://www.python.org/downloads/) 3.11 oder neuer.

```powershell
.\setup.ps1
```

Falls PowerShell das Skript blockiert: `powershell -ExecutionPolicy Bypass -File .\setup.ps1`.

Das Skript legt `.venv` an, installiert die Abhängigkeiten und erstellt Verknüpfungen im Startmenü und im Autostart (`-NoAutostart` lässt den Autostart weg).

API-Key als Benutzer-Umgebungsvariable setzen (danach TypeAssist neu starten):

```powershell
[Environment]::SetEnvironmentVariable("ANTHROPIC_API_KEY", "sk-ant-...", "User")
```

Standard-Provider ist Anthropic (`claude-haiku-5-5`, effort `low`). Den Key nicht in `config.toml` eintragen, wenn du die Datei versionierst. Für Gemini, OpenAI oder ein lokales Modell (Ollama, LM Studio) den `[provider]`-Block in `config.toml` anpassen; Beispiele stehen dort. `type = "test"` ist ein Offline-Provider, der den Text nur in Großbuchstaben zurückgibt (zum Ausprobieren ohne Key).

## Bedienung

Das grüne „T“ im Infobereich zeigt den Status (grün aktiv, orange arbeitet, grau pausiert). Rechtsklick: Pausieren, Konfiguration öffnen/neu laden, Log, Beenden. `Strg+Alt+P` pausiert bzw. setzt fort.

## Wie es funktioniert / Grenzen

- Ein globaler Tastatur-Hook merkt sich die zuletzt getippten Zeichen. Endet die Eingabe auf einen Trigger, löscht TypeAssist den Trigger, markiert den Text (`Strg+A`), kopiert ihn, schickt ihn an die KI und fügt das Ergebnis per `Strg+V` ein. Der vorherige Text-Inhalt der Zwischenablage wird danach wiederhergestellt (Bilder/Dateien in der Zwischenablage gehen dabei verloren).
- **Word, OneNote, LibreOffice, Obsidian, Notion:** Hier würde `Strg+A` das ganze Dokument erfassen. In den unter `paragraph_apps` gelisteten Programmen wird deshalb nur der aktuelle Absatz verarbeitet (`Strg+Umschalt+↑`). Global umstellbar mit `scope = "paragraph"`.
- Wechselst du während der Verarbeitung das Fenster, wird nichts eingefügt; das Ergebnis liegt dann in der Zwischenablage.
- Programme, die mit Administratorrechten laufen, sieht der Hook nicht (Windows-Sicherheitsgrenze), außer TypeAssist läuft ebenfalls als Administrator.
- In `ignore_apps` (z.B. Passwortmanager) werden Trigger ignoriert.
- In Passwortfeldern (per UI Automation erkannt) werden Trigger und Menü ignoriert.

## Datenschutz & Sicherheit

TypeAssist arbeitet technisch mit einem **globalen Tastatur-Hook**, also wie ein Keylogger. Deshalb transparent:

- Gepuffert werden nur die letzten 300 Zeichen, ausschließlich im Arbeitsspeicher, um Trigger zu erkennen. Es wird nichts davon gespeichert oder versendet.
- Text geht nur bei einem Trigger bzw. einer Menüauswahl an den konfigurierten Provider – und nur dorthin. Mit einem lokalen Modell (Ollama, LM Studio) verlässt nichts den Rechner.
- `typeassist.log` enthält nur Befehlsnamen, Textlängen und Dauer – keinen Text und keine eigenen Anweisungen.
- Was TypeAssist in die Zwischenablage schreibt (Ergebnis, wiederhergestellter Inhalt), ist vom Windows-Zwischenablageverlauf (Win+V) und der Cloud-Synchronisierung ausgenommen. Das `Strg+C` beim Auslesen führt aber die Ziel-App selbst aus; diese Kopie kann im Verlauf landen, wenn er aktiviert ist.
- Antivirenprogramme können Tastatur-Hooks als verdächtig melden. Der komplette Quellcode liegt hier offen.
