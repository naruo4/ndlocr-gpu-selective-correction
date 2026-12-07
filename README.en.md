# NDLOCR-Lite GPU + AI Correction Pipeline

[日本語](README.md)

An unofficial command-line tool that turns scanned books and other documents into searchable, copyable PDFs. It uses the CUDA execution path in the [National Diet Library's NDLOCR-Lite v2.0](https://github.com/ndl-lab/ndlocr-lite), checks likely recognition errors with AI, and adds a positioned text layer while preserving the appearance of the original pages.

## Getting started

**Windows 11 native**. Extract the portable ZIP and run `run_gui.bat`. Install an NVIDIA driver and LM Studio separately. [Windows portable setup guide](docs/windows-portable.md)

**Linux and WSL2**. Follow the [Linux and WSL2 setup](#setup) for the Bash CUI or local Web UI.

## How it works

1. **Initial OCR.** NDLOCR-Lite detects the layout on CUDA and produces text and coordinates for each line.
2. **Candidate selection.** Rules flag suspicious lines, and a text LLM scans the OCR text from every page in context-aware batches. The two sets are merged by line ID.
3. **Image verification.** A vision model checks candidate lines against crops of the source page and their surroundings. It can take a second look at just the target line. Only accepted replacements are applied. Lines judged unreadable retain their original OCR text.
4. **Searchable PDF generation.** The pipeline applies corrections line by line and overlays invisible text on the page backgrounds. It selects a background based on PDF structure and checks page counts, text extraction, and sample renders.

**Text from every page informs candidate selection, while image-based correction is limited to candidate lines.** The goal is to make scanned documents searchable and keep their original appearance. AI can miss errors or make incorrect changes. If a line has no usable response after retries, its original OCR text is retained and the validation report lists it as unresolved. API failures and failures in PDF search or rendering validation stop publication.

## Linux and WSL2 requirements

- Linux (x86_64) or Windows 11 with WSL2 (Ubuntu, x86_64). On Windows, run the OCR pipeline in WSL2 and LM Studio on Windows. macOS, AMD/Intel GPUs, and CPU-only execution are outside the supported scope.
- An NVIDIA GPU and a driver compatible with CUDA 12.8 or later in the CUDA 12 series.
- Python 3.12, Git, Bash, and internet access to download models and dependencies.
- An OpenAI-compatible API with image input, such as [LM Studio](https://lmstudio.ai/).

Tested configurations: Linux Mint 22.1 and Windows 11 + WSL2 (Ubuntu 26.04, tested inside a virtual machine), RTX 5070 Ti (16 GB), Python 3.12, ONNX Runtime GPU 1.26.0, CUDA 12 and cuDNN 9. LM Studio was tested with Qwen3-VL-8B and Qwen3.5-4B. Performance and compatibility with other GPUs or models are not guaranteed.

## Setup

### 1. Prepare the GPU and operating system

**Linux:** Install the NVIDIA driver and run `nvidia-smi` in a terminal to confirm that your GPU is recognized.

**Windows 11:** Install the NVIDIA driver on Windows. If WSL2 is not installed, run the following in an administrator PowerShell, then follow the prompts to restart and initialize Ubuntu.

```powershell
wsl --install -d Ubuntu
```

Check that Ubuntu is listed as version 2 in `wsl -l -v` in PowerShell. Run the following setup commands inside the Ubuntu terminal. Verify that `nvidia-smi` works in WSL too. **Do not install a Linux NVIDIA driver inside WSL.** See the [Microsoft WSL installation guide](https://learn.microsoft.com/windows/wsl/install) and [NVIDIA CUDA on WSL guide](https://docs.nvidia.com/cuda/wsl-user-guide/).

The Python dependencies below install CUDA 12 and cuDNN 9 runtime libraries into the virtual environment. A separate, full CUDA Toolkit installation is normally unnecessary. The CUDA Version shown by `nvidia-smi` describes driver compatibility, not the version of the CUDA runtime actually in use.

### 2. Clone the repository and prepare Python 3.12

Run these commands as a regular user in Ubuntu, Linux Mint or WSL2 (adapt the package manager commands for other Linux distributions):

```bash
sudo apt update
sudo apt install -y git curl ca-certificates fonts-noto-cjk
cd ~
git clone https://github.com/naruo4/ndlocr-gpu-selective-correction.git
cd ndlocr-gpu-selective-correction
```

For WSL2, keeping the repository in your Linux home directory (`~`) is recommended.

`fonts-noto-cjk` is required for Japanese PDF text-layer search and validation. Omitting Japanese fonts can cause PDF output validation to fail, so ensure Japanese fonts are installed on all target systems, including WSL2.

**If Python 3.12 is available from your distribution** (e.g. Ubuntu 24.04, Linux Mint 22.x):

```bash
sudo apt install -y python3.12 python3.12-venv
python3.12 -m venv .venv
```

**If Python 3.12 is not available from your distribution** (e.g. Ubuntu 26.04), use [uv](https://docs.astral.sh/uv/getting-started/installation/) to install it instead. Choose only one of these two Python setup methods.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
uv venv --python 3.12 --seed .venv
```

### 3. Install dependencies and the OCR engine

Run as a regular user from the repository root:

```bash
.venv/bin/python -m pip install -r PIPELINE/requirements-pipeline.txt
bash scripts/setup_engine.sh
[ -f PIPELINE/pipeline_config.env ] || cp PIPELINE/pipeline_config.env.example PIPELINE/pipeline_config.env
mkdir -p INPUT
bash PIPELINE/run_ndlocr_pipeline.sh --check
```

Setup fetches a pinned upstream NDLOCR-Lite commit into `.engine/ndlocr-lite` and applies patches for CUDA checks, single-worker recognition, and pypdfium2 v5 rendering. It also downloads the models and verifies their SHA-256 hashes. The first download may take some time and requires several GB of free storage.

`--check` verifies dependencies, model hashes, and initializes all four CUDA model sessions. The message `[OK] Dependencies, weights and all four CUDA model sessions verified` indicates that OCR is ready. Individual operations may still run on the CPU, but the pipeline stops if an entire model session falls back to the CPU. This check does not contact LM Studio.

### 4. Configure LM Studio

1. Install LM Studio and download a vision-capable model (e.g. Qwen3.5-4B or Qwen3-VL-8B).
2. Start the local API server from the Developer tab (default port: 1234).
3. Set `LLM_BASE_URL` in `PIPELINE/pipeline_config.env` to match the running server.

| Setup | Endpoint |
| --- | --- |
| LM Studio on the same Linux system | `http://127.0.0.1:1234/v1` (default) |
| WSL2 connecting to Windows LM Studio (mirrored networking) | `http://127.0.0.1:1234/v1` |
| WSL2 connecting to Windows LM Studio (NAT networking) | `http://<Windows host IP address>:1234/v1` |

With WSL2 NAT networking, run `ip route show default` in Ubuntu; the address after `via` is normally the Windows host IP. Enable **Serve on Local Network** in LM Studio and allow connections from WSL through the Windows firewall only as needed. Restrict access to trusted networks, avoid exposing the server publicly, and use API token authentication where appropriate. CORS does not need to be enabled because the pipeline is not a browser client. Switching WSL networking modes is not required. See the [Microsoft WSL networking guide](https://learn.microsoft.com/windows/wsl/networking) and [LM Studio server settings](https://lmstudio.ai/docs/developer/core/server/settings).

Check connectivity (replace the URL with your actual endpoint; include a Bearer token if authentication is enabled):

```bash
curl --fail --max-time 10 http://127.0.0.1:1234/v1/models
```

The default `LLM_MODEL=auto` selects the only loaded vision-capable model in LM Studio at the handoff after OCR. If more than one vision model is loaded, leave only the intended model. For other OpenAI-compatible APIs, configure `LLM_BASE_URL` (normally ending in `/v1`) and the exact `LLM_MODEL` identifier. If authentication is required, add `export LLM_API_KEY="your actual API token"` to the config file, then restrict its permissions with `chmod 600 PIPELINE/pipeline_config.env`. Comment out the default `LLM_REASONING_EFFORT=none` line if your API does not accept this parameter.

## Running the pipeline

Place one or more PDFs in `INPUT/` and run from the repository root:

```bash
bash PIPELINE/run_ndlocr_pipeline.sh
```

To open the WSL input folder in Windows Explorer, run `explorer.exe "$(wslpath -w "$PWD/INPUT")"` in the Ubuntu terminal. To process an explicit PDF instead:

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "/path/to/book.pdf"
```

With no PDF arguments, the tool processes PDFs in `INPUT/`. If GPU memory is limited, leave the LM Studio model unloaded during initial OCR. In an interactive run, load it when prompted after OCR. For unattended runs, the model must be available when correction starts.

The default `OUTPUT/` contains `<name>_raw.txt`, `<name>_corrected.txt`, `<name>_corrected.json`, `<name>_corrected.pdf`, and validation and run reports. The source PDF is never overwritten. Intermediate files are stored in `PIPELINE/work/`. The pipeline caches the initial OCR results and the AI responses from candidate selection and image verification separately. It reuses each cache when its inputs and settings match. Changing only the output destination reuses the verified result. If an existing result conflicts, the pipeline saves the new run in a separate subdirectory. You can also specify an output directory explicitly. Changes to dependencies or OCR settings rerun the affected intermediate stages.

```bash
bash PIPELINE/run_ndlocr_pipeline.sh --work-dir "/path/to/work" --output-dir "/path/to/output" "/path/to/book.pdf"
```

## Local web UI

After setting up the Python environment and OCR engine above, run the following command from the repository root. The web UI uses the existing dependencies.

```bash
.venv/bin/python WEBUI/server.py
```

Open [http://127.0.0.1:7861/](http://127.0.0.1:7861/) in your browser. If the port is in use, specify another one, for example `--port 7862`, and open the URL printed in the terminal.

1. Use **GPU・動作環境を確認** to check the Japanese font and all four CUDA model sessions.
2. Unload the model in LM Studio. Select one or more PDFs and click **処理を開始**. The defaults are 300 DPI and `OUTPUT/`.
3. When the job reaches **LM Studioの準備待ち**, load a vision-capable model in LM Studio and click **再開**. The default `auto` setting requires exactly one loaded vision-capable model.
4. Open the outputs and validation report for each PDF. Unresolved lines retain the original OCR text.

Jobs continue when the browser closes. Reopen the same URL to see job history and current status. **同じ設定で再実行** retries with the original settings and reuses available checkpoints. A cancellation requested during PDF generation and validation takes effect when processing for that PDF finishes.

Uploaded PDFs and job history stay in `.webui/`. Intermediate data stays in `PIPELINE/work/`. Both directories can contain document text or images. Under **校正API・OCR・保存先の設定**, you can set the API base URL, model ID, and optional API key. If LM Studio runs on another machine or in a virtual machine, select **LM Studio（ローカル・LAN）** and enter a private IP address, for example `http://192.168.122.209:1234/v1`. OCR text and image crops around candidate lines are sent to the configured endpoint. To use an external OpenAI-compatible API, enter an HTTPS base URL and a vision-capable model ID, then confirm the data transfer. The external API receives OCR text and image crops around candidate lines. The UI keeps API keys out of job history and asks for them again when retrying.

## Supported PDFs and limitations

- The primary target is scanned books and documents stored as image PDFs. PDFs with an existing invisible OCR text layer can also be processed if the layer can be removed safely or the background can be reconstructed from dominant page images.
- PDFs with visible text, complex vector graphics, or encryption may be unsupported or fail processing. If a safe background cannot be established while preserving the source appearance, PDF output stops; corrected TXT, JSON and other intermediate results remain in `PIPELINE/work/`.
- AI correction cannot fix every recognition error. PDF validation checks searchability and visual appearance, not the correctness of every recognized character.
- This project is an alpha release. Processing speed depends on the CPU, GPU, input PDF and AI model.

## Data and license

The default API is local. If you configure an external API, it receives OCR text from all pages and image crops around candidate lines. The work directory stores intermediate text, images, and model responses. The launcher sources its configuration as Bash, so use a trusted configuration file.

The pipeline code and documentation in this repository are licensed under **CC BY 4.0**, the same license used by the upstream project. See [LICENSE](LICENSE) and [third-party notices](THIRD_PARTY_NOTICES.md) for upstream attribution, modifications, and the DINOv3 terms that apply to the layout model.
