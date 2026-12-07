# NDLOCR-Lite GPU + AI Correction Pipeline

[日本語](README.md)

An unofficial tool that turns scanned books and documents into **searchable, copyable PDFs**. It combines GPU OCR from the [National Diet Library's NDLOCR-Lite v2.0](https://github.com/ndl-lab/ndlocr-lite) with selective correction by a vision-capable LLM.

Process multiple PDFs in a single workflow, from initial OCR to AI correction, PDF generation and validation. The pipeline preserves the appearance of the pages and never overwrites the source PDF.

- **GPU-accelerated OCR:** NVIDIA CUDA accelerates text recognition.
- **Selective AI correction:** scan OCR text from every page for suspicious lines, then check those candidates and surrounding image crops with an LLM, rather than sending every full-page image.
- **Local-first:** use LM Studio for correction without requiring an external API.
- **GUI and CLI:** both run the same pipeline.
- **Cancellation and retry:** reuse verified intermediate results instead of repeating unnecessary OCR or correction.

## Choose an installation method

| Environment or preference | Installation |
| --- | --- |
| Windows 11: simplest installation | [Portable edition (recommended)](#windows-11-portable-edition) |
| Linux or Windows 11 with WSL2 | [Linux and WSL2 setup](#setup) |
| Windows 11: manage your own Python environment | [Source installation (advanced)](#windows-11-source-installation) |

WSL2 is not required for native Windows. All three methods use the same OCR, AI correction and PDF generation pipeline and provide both the GUI and CLI.

## Requirements

- Windows 11 x64, Linux x86_64, or Windows 11 + WSL2 (Ubuntu x86_64).
- An NVIDIA GPU and a driver compatible with the bundled or specified CUDA 12-series runtime (12.8 or later in that series). A separate full CUDA Toolkit installation is normally unnecessary.
- An OpenAI-compatible API with image input. For local correction, install [LM Studio](https://lmstudio.ai/) and download a vision-capable model separately.
- Sufficient disk space for PDFs, intermediate data and outputs. Initial downloads and extraction also require several GB.

macOS, AMD/Intel GPUs and CPU-only execution are outside the supported scope.

**Tested environments:** Linux Mint 22.1, native Windows 11 and WSL2 (Ubuntu 26.04; Windows tested in a VM with GPU passthrough), RTX 5070 Ti (16 GB VRAM), Python 3.12, ONNX Runtime GPU 1.26.0, CUDA 12 and cuDNN 9. LM Studio was tested with Qwen3-VL-8B and Qwen3.5-4B. Compatibility and performance with other GPUs or models are not guaranteed.

## Windows 11 portable edition

The portable ZIP (about 2.1 GB) includes Python, CUDA and cuDNN runtime libraries, Visual C++ runtime DLLs, a Japanese font, NDLOCR-Lite and its four OCR models. **Install the NVIDIA driver and LM Studio separately.** There is no need to install Python, Git, WSL2, the CUDA Toolkit or a separate Visual C++ runtime.

1. Open [GitHub Releases](https://github.com/naruo4/ndlocr-gpu-selective-correction/releases) and download `NDLOCR-Windows-x64.zip` and `SHA256SUMS.txt` from the Assets of a release that includes them. If the portable asset has not been published yet, use the source installation below.
2. Run the following in PowerShell and verify that the SHA-256 matches the value in `SHA256SUMS.txt` (assuming the ZIP is in Downloads).

   ```powershell
   Get-FileHash -LiteralPath "$HOME\Downloads\NDLOCR-Windows-x64.zip" -Algorithm SHA256
   ```

3. In File Explorer, extract all files to a writable local folder. Open the extracted `NDLOCR-Windows-x64` folder and double-click `run_gui.bat`.
4. The browser opens automatically. Continue with [Using the GUI](#using-the-gui).

No administrator privileges, system PATH changes or PowerShell execution policy changes are needed. Starting the GUI does not require PowerShell. See the [Windows portable guide (Japanese)](docs/windows-portable.md) for additional details.

## Setup

Source installation for Linux and WSL2. The commands below apply to Ubuntu and Linux Mint.

### 1. Prepare the GPU and operating system

**Linux:** Install the NVIDIA driver and run `nvidia-smi` in a terminal to verify that the GPU is recognized.

**If using WSL2:** Install the NVIDIA driver on Windows. If WSL2 is not installed, run the following in an administrator PowerShell.

```powershell
wsl --install -d Ubuntu
```

Follow the prompts to initialize Ubuntu. Confirm that its version is 2 with `wsl -l -v`. Verify `nvidia-smi` inside Ubuntu as well. **Do not install a Linux NVIDIA driver inside WSL.** See the [Microsoft WSL installation guide](https://learn.microsoft.com/windows/wsl/install) and [NVIDIA CUDA on WSL guide](https://docs.nvidia.com/cuda/wsl-user-guide/).

### 2. Clone the repository and prepare Python 3.12

Run the following as a regular user in a Linux or Ubuntu terminal.

```bash
sudo apt update
sudo apt install -y git curl ca-certificates fonts-noto-cjk
cd ~
git clone https://github.com/naruo4/ndlocr-gpu-selective-correction.git
cd ndlocr-gpu-selective-correction
```

For WSL2, keep the repository in the Linux home directory. Do not omit `fonts-noto-cjk`: Japanese fonts are required for PDF text search and validation.

Choose one of the following methods to create a Python 3.12 virtual environment.

**If Python 3.12 is available from the distribution** (e.g. Ubuntu 24.04, Linux Mint 22.x):

```bash
sudo apt install -y python3.12 python3.12-venv
python3.12 -m venv .venv
```

**If it is not available** (e.g. Ubuntu 26.04): use [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
uv venv --python 3.12 --seed .venv
```

### 3. Install dependencies and the OCR engine

Run as a regular user from the repository root.

```bash
.venv/bin/python -m pip install -r PIPELINE/requirements-pipeline.txt
bash scripts/setup_engine.sh
[ -f PIPELINE/pipeline_config.env ] || cp PIPELINE/pipeline_config.env.example PIPELINE/pipeline_config.env
mkdir -p INPUT
bash PIPELINE/run_ndlocr_pipeline.sh --check
```

The Python virtual environment receives the required CUDA 12 and cuDNN 9 runtime libraries. Setup fetches a pinned NDLOCR-Lite commit, applies patches, and verifies the SHA-256 hashes of its four OCR models.

When `[OK] Dependencies, weights and all four CUDA model sessions verified` appears, OCR is ready. The `--check` command does not contact LM Studio.

To start the GUI:

```bash
.venv/bin/python WEBUI/server.py
```

Open [http://127.0.0.1:7861/](http://127.0.0.1:7861/) in your browser. With WSL2, use the Windows browser.

### 4. Configure LM Studio

Continue with [Configuring the correction API](#configuring-the-correction-api), which applies to every installation method. Pay particular attention to the endpoint when connecting from WSL2 to LM Studio on Windows.

## Windows 11 source installation

For users who prefer to manage their own Python environment. Instead of downloading the portable ZIP, install runtime dependencies with pip. Prepare native Windows Python 3.12 x64, Git, an NVIDIA driver, Japanese fonts and the x64 Visual C++ runtime (see [Visual C++ redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist) if needed).

Run in PowerShell:

```powershell
Set-Location $HOME
git clone --config core.autocrlf=false https://github.com/naruo4/ndlocr-gpu-selective-correction.git
Set-Location .\ndlocr-gpu-selective-correction
py -3.12 -m venv .venv
$Py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $Py -m pip install -r .\PIPELINE\requirements-windows.txt
& $Py -m pip check
& $Py -B .\scripts\setup_engine.py
New-Item -ItemType Directory -Force .\INPUT | Out-Null
& $Py -X utf8 -u .\PIPELINE\pipeline_windows.py --check
```

Check that each command succeeds. If Japanese fonts are missing, add the Windows Japanese supplemental fonts. CUDA DLLs are loaded from the specified Python environment; relying solely on system-wide CUDA and cuDNN is not a supported installation method.

Start the GUI:

```powershell
& $Py -X utf8 -u .\WEBUI\server.py --open-browser
```

The source installation uses `.venv`, not the portable edition's `run_gui.bat` or `run_cui.bat`. Calling Python directly as shown above does not require changing the PowerShell execution policy.

## Configuring the correction API

### LM Studio (recommended)

1. Install LM Studio and download a vision-capable model (e.g. Qwen3.5-4B or Qwen3-VL-8B).
2. Start the local API server in the Developer tab (default port: 1234).
3. Configure the API base URL according to your environment.

| Setup | API base URL |
| --- | --- |
| Native Windows or Linux: LM Studio on the same OS | `http://127.0.0.1:1234/v1` |
| WSL2: LM Studio on Windows, mirrored networking | `http://127.0.0.1:1234/v1` |
| WSL2: LM Studio on Windows, NAT networking | `http://<Windows host IP>:1234/v1` |
| LM Studio on another PC | `http://<private IP of that PC>:1234/v1` |

With WSL2 NAT networking, the address after `via` in `ip route show default` is normally the Windows host IP. For connections from another OS or machine, enable **Serve on Local Network** in LM Studio and allow the connection through the firewall if necessary. Limit access to trusted networks; do not expose the server publicly. CORS and switching WSL networking modes are not required. See [WSL networking](https://learn.microsoft.com/windows/wsl/networking) and [LM Studio server settings](https://lmstudio.ai/docs/developer/core/server/settings).

The default model ID is `auto`. At the handoff after OCR, it uses the only loaded vision-capable model. If multiple vision models are loaded, leave only the one you intend to use.

### External OpenAI-compatible APIs

Other OpenAI-compatible APIs with image input are also supported. In the GUI, select **外部のOpenAI互換API** (external OpenAI-compatible API), enter an HTTPS base URL (normally ending in `/v1`), the exact model ID and an API key if required, and confirm the data transfer. `auto` is intended for LM Studio.

The external API receives the OCR text from all pages and image crops around correction candidates. Check the service's terms, copyright, personal information and confidentiality requirements before sending documents. Verify the configured endpoint even when using a local API.

## Using the GUI

Start the GUI using your chosen installation method and open [http://127.0.0.1:7861/](http://127.0.0.1:7861/). The interface is in Japanese.

1. Click **GPU・動作環境を確認** (check GPU and environment) to verify Japanese fonts and all four CUDA model sessions.
2. Under **校正API・OCR・保存先の設定** (settings), configure the base URL and model ID. If a model is loaded, use **APIの接続を確認** (check API connection) to verify the endpoint and model. OCR defaults to 300 DPI and the output directory defaults to `OUTPUT/`.
3. Unload the LM Studio model to free GPU memory, select or drag and drop PDFs, then click **処理を開始** (start processing). The limit is 100 files per job, 4 GiB per file.
4. At **LM Studioの準備待ち** (waiting for LM Studio), load your vision-capable model and click **再開** (resume). With an external API, processing proceeds through the configured API.
5. Once processing finishes, review the per-PDF results and validation report, and retrieve the corrected PDF or text.

**Settings are fixed when the job starts.** To change the endpoint, model ID or other settings, cancel the active job and start a new one. Resuming or retrying uses the original settings.

Jobs continue when the browser closes. Reopen the same URL to check progress and history. After cancelling, **同じ設定で再実行** (retry with the same settings) reuses available checkpoints. Cancelling during PDF generation and validation takes effect once that PDF finishes processing.

To avoid overlapping GPU work, wait for another running job to finish or cancel it before starting a new job. The GUI listens on localhost. If the default port is in use, append `--port 7862` or another available port to the launch command.

## Using the CLI

Run commands from the root folder of your chosen installation. With no PDF arguments, the CLI processes all PDFs in `INPUT/`. You can also specify a PDF path.

| Environment | GPU check | Run |
| --- | --- | --- |
| Windows portable (PowerShell) | `.\run_cui.bat --check` | `.\run_cui.bat` |
| Windows source (PowerShell) | `& .\.venv\Scripts\python.exe -X utf8 -u .\PIPELINE\pipeline_windows.py --check` | `& .\.venv\Scripts\python.exe -X utf8 -u .\PIPELINE\pipeline_windows.py` |
| Linux/WSL2 (Bash) | `bash PIPELINE/run_ndlocr_pipeline.sh --check` | `bash PIPELINE/run_ndlocr_pipeline.sh` |

To open the WSL2 input folder in Windows File Explorer, run `explorer.exe "$(wslpath -w "$PWD/INPUT")"` in Ubuntu.

Examples with explicit PDF paths:

```powershell
.\run_cui.bat "C:\Documents\book.pdf"
```

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "/path/to/book.pdf"
```

Use `--work-dir` and `--output-dir` to choose where intermediate data and verified results are saved. Explicit input PDFs are processed from their original locations. If GPU memory is limited, keep the LLM unloaded during initial OCR and follow the terminal prompt to load it and resume. For unattended execution, the model must be available when correction starts.

**CLI configuration:**

- Linux/WSL2: copy `PIPELINE/pipeline_config.env.example` to `PIPELINE/pipeline_config.env` and configure `LLM_BASE_URL`, `LLM_MODEL` and other settings. Bash sources this file, so use only trusted configurations.
- Windows: copy `PIPELINE/pipeline_config.windows.toml.example` to `PIPELINE/pipeline_config.windows.toml` and edit it. Environment variables override TOML values. Do not put API keys in TOML; set the `LLM_API_KEY` environment variable in PowerShell if needed.
- For an external API, specify the exact model ID. If the API does not support `LLM_REASONING_EFFORT=none`, set it to an empty value or comment out the corresponding configuration line. If storing an API key in the Linux configuration file, restrict access with `chmod 600 PIPELINE/pipeline_config.env`.

GUI settings are configured in the browser, independently of the CLI configuration files.

## Outputs and retrying

Results normally appear in `OUTPUT/`.

| File | Contents |
| --- | --- |
| `<name>_corrected.pdf` | Searchable PDF preserving the original appearance |
| `<name>_raw.txt` | Initial OCR text |
| `<name>_corrected.txt` | AI-corrected text |
| `<name>_corrected.json` | Corrected OCR data including coordinates |
| `<name>_validation_report.txt` | Correction application and PDF validation report |
| `<name>_pipeline_report.json` | Pipeline execution and output information |

The source PDF is never deleted or overwritten. Conflicting results are saved in a separate folder. Intermediate results stay in `PIPELINE/work/`. GUI uploads and job history stay in `.webui/`.

The pipeline reuses verified initial OCR and correction results when their inputs, models, settings and dependencies match. It reruns the stages affected by changed conditions; changing only the output destination can reuse verified results. Deleting intermediate data removes the ability to reuse it, so do not delete it during processing.

## How it works

1. **Initial OCR (NDLOCR-Lite):** CUDA is used for layout detection and line recognition, producing text, coordinates and recognition information. All four CUDA model sessions are checked. The pipeline stops if an entire session falls back to the CPU (individual operations may still run on the CPU).
2. **Candidate selection (custom stages 0 and 1):** rules, including recognition confidence, identify suspicious lines; a text LLM also scans all pages in context-aware batches. The two candidate sets are merged by line.
3. **Image-based correction (custom stage 2):** the pipeline crops candidate lines from the original pages using their coordinates and asks a vision-capable LLM to verify them. It can take another look at the target line alone and applies only accepted replacements.
4. **PDF generation and validation (custom stage 3):** select a page background and overlay an invisible corrected text layer. Check page count, text extraction and searchability, and sample renders. Save the PDF as a verified result only after validation succeeds.

By using text from every page to identify candidates and limiting image-based correction to those candidates, the design reduces image input to the LLM compared with repeatedly processing full-page images. Speed depends on PDF structure, CPU, GPU, the number of candidates and the selected LLM.

## Supported PDFs and limitations

- The main target is scanned books and documents stored as image PDFs. PDFs with an existing invisible text layer can also be processed if that layer can be safely removed or the background can be reconstructed from dominant page images.
- PDFs with visible text, complex vector graphics, or encryption may be unsupported or fail processing. If a safe page background cannot be established, PDF output stops; corrected TXT, JSON and other intermediate data are retained.
- AI may miss recognition errors or introduce incorrect corrections. Unreadable or unresolved lines after retries retain their original OCR text. Validation checks searchability and appearance, not recognition accuracy.
- API communication failures or PDF validation failures prevent publication of successful results. Intermediate data can be reused when retrying.
- This is an alpha release. Keep the original PDF and review the outputs.

## Updates and troubleshooting

- **CUDA check fails:** use `nvidia-smi` to check the GPU. Its CUDA Version indicates driver compatibility, not the runtime version used by the pipeline. Ensure the portable ZIP is fully extracted or, for a source installation, the specified Python environment contains the required dependencies.
- **Cannot connect to LM Studio:** check that the server is running, the base URL is correct and the vision model is loaded. With WSL2 NAT networking, `127.0.0.1` normally refers to WSL itself. Start a new GUI job after changing settings.
- **Updating:** extract a new portable ZIP to a separate folder (existing inputs, outputs, configuration and history are not automatically migrated). For source installations, update the repository and repeat your OS-specific dependency installation, engine setup and GPU check as needed. There is no need to delete existing inputs, outputs, settings or caches.

## Data and license

The default API is local. The configured API receives OCR text and image crops around candidate lines. Take care when using external services. The work directory and GUI history also store document text, images and model responses. API keys entered in the GUI are not saved in job history and may need to be entered again when retrying.

The custom pipeline code and documentation are licensed under **CC BY 4.0**. NDLOCR-Lite was created by the National Diet Library of Japan. This is an unofficial project using the upstream CUDA execution path, with patches for CUDA session checks, single-worker line recognition and PDFium v5 support. OCR models, bundled DLLs and libraries, fonts and other third-party components are subject to their respective terms.

- [LICENSE](LICENSE)
- [Third-party notices](THIRD_PARTY_NOTICES.md), including upstream attribution, DINOv3 and portable edition components
- [Windows portable build and detailed instructions (Japanese)](docs/windows-native-step5.md)
- [Cross-platform comparison and validation (Japanese)](docs/windows-native-step6.md)
