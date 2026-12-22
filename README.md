# clip-offload-automation

A lightweight Windows Python automation tool that watches your **CapCut Export** folder, automatically uploads finished video exports to **Google Drive**, verifies file integrity via MD5 checksum, and pops up a quick confirmation prompt before moving the local export to the **Windows Recycle Bin**.

---

## 1. Workflow Context

Part **2 of 2** in a two-repo highlight pipeline (paired loosely with `nvidia-session-bundler`, though completely standalone):

1. **Edit & Export:** Raw gaming highlights are compiled and edited in CapCut, then exported as a finished `.mp4` into a local CapCut export directory.
2. **Detect & Wait (This Project):** Detects the new exported video and waits until CapCut completely finishes rendering and releases the Windows file lock.
3. **Upload & Verify (This Project):** Performs a resumable upload to a designated Google Drive folder and verifies that Google Drive's `md5Checksum` + file size match the local file 100%.
4. **Prompt & Recycle (This Project):** Pops up a quick native Windows confirmation prompt -> if confirmed, moves the local exported video to the **Windows Recycle Bin** (`send2trash`) to save laptop storage.

---

## 2. Core Requirements

- **Language:** Python 3.11+ (Windows)
- **Render-Complete Detection:** Must never upload a partially rendered CapCut export. Wait for file size stability + exclusive file-lock check + ignore temporary/cache filenames.
- **Official Google Drive API Upload:**
  - OAuth2 Desktop flow (`credentials.json` -> cached `token.json`).
  - Chunked **resumable upload** (`MediaFileUpload(..., resumable=True)`) so large 1–10 GB highlight videos survive brief Wi-Fi hiccups.
  - Optional date/month subfolder auto-organization on Drive (e.g., `Gaming Highlights/2026-12/`).
- **Strict Verification Before Cleanup:**
  - Compute local MD5 hash while streaming and compare against the uploaded Drive file's `md5Checksum` and `size`.
  - If verification fails, **never** prompt to delete; show an error alert instead.
- **Safe Cleanup (Confirmation Prompt + Recycle Bin):**
  - Never use `os.remove()`.
  - Show a native Windows Yes/No dialog (`ctypes.windll.user32.MessageBoxW`):
    > *"Uploaded `Highlight_Reel.mp4` (1.85 GB) to Google Drive (MD5 verified). Move local file to Recycle Bin?"*
  - On **Yes**, send to Windows Recycle Bin via `send2trash` and show a toast notification with freed GB.
  - Record uploaded file hashes in a tiny local `state.json` so files kept locally aren't re-uploaded repeatedly.

---

## 3. Proposed Repo Structure

```text
capcut-drive-sync/
├── README.md
├── requirements.txt
├── config.example.toml
├── .gitignore             # Excludes credentials.json, token.json, state.json, config.toml
├── src/
│   ├── __init__.py
│   ├── main.py            # CLI entry point (--watch, --sync-once, --auth)
│   ├── config.py          # Loads & validates config.toml
│   ├── file_ready.py      # Ensures CapCut finished rendering & released file lock
│   ├── drive_client.py    # Google Drive OAuth2, folder lookup, resumable upload, MD5 check
│   ├── state.py           # Tracks already-uploaded exports to prevent duplicate uploads
│   ├── prompts.py         # Native Windows MessageBox prompt + winotify toast alerts
│   └── watcher.py         # watchdog observer monitoring CapCut export directory
└── tests/
    └── test_verification.py  # Unit tests for MD5 matching, state tracking, temp-file filtering
```

---

## 4. Configuration (`config.toml`)

```toml
[paths]
# Folder where CapCut saves exported videos
capcut_export_dir = 'C:\Users\atsus\Videos\CapCut'
credentials_file = "credentials.json"
token_file = "token.json"
state_file = "state.json"

[drive]
# Target Google Drive Folder ID (from the Drive folder URL)
target_folder_id = "YOUR_GOOGLE_DRIVE_FOLDER_ID"
# Optional: group uploads into YYYY-MM subfolders inside target_folder_id
organize_by_month = true
chunk_size_mb = 16

[watcher]
video_extensions = [".mp4", ".mov", ".mkv"]
# Seconds file size must remain unchanged + unlocked before starting upload
render_settle_seconds = 5
ignore_prefixes = [".", "~", "temp", "tmp"]
```

---

## 5. Quickstart & Usage

### 1. Install Dependencies (Python 3.11+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Create Google Cloud Desktop OAuth Credentials

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create a project.
2. Enable **Google Drive API** under **APIs & Services -> Library**.
3. Configure the **OAuth consent screen** and add your Google account under **Test users**.
4. Go to **APIs & Services -> Credentials -> Create Credentials -> OAuth client ID** -> choose **Desktop app** -> download the JSON file.
5. Save it as `credentials.json` in the project root (gitignored).

### 3. Configure `config.toml`

Copy `config.example.toml` to `config.toml` (gitignored), set `capcut_export_dir` to your CapCut export folder, and paste your Google Drive Folder ID from `https://drive.google.com/drive/folders/<FOLDER_ID>` into `target_folder_id`.

### 4. Authenticate & Run

```powershell
# One-time browser sign-in (saves gitignored token.json)
.\.venv\Scripts\python.exe -m src.main --auth

# Scan export folder once, upload new exports, verify MD5, and prompt
.\.venv\Scripts\python.exe -m src.main --sync-once

# Watch continuously in the background for new CapCut exports
.\.venv\Scripts\python.exe -m src.main --watch
```

### 5. Run Unit Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

---

## 6. Dependencies (`requirements.txt`)

```text
watchdog>=4.0.0
send2trash>=1.8.3
winotify>=1.1.0
google-api-python-client>=2.120.0
google-auth-httplib2>=0.2.0
google-auth-oauthlib>=1.2.0
pytest>=8.0.0
```
