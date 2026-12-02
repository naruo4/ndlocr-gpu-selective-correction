# NDLOCR-Lite GPU + AI Correction Pipeline

[日本語](README.md)

An unofficial command-line tool that turns scanned books and other documents into searchable, copyable PDFs. It uses the CUDA execution path in the [National Diet Library's NDLOCR-Lite v2.0](https://github.com/ndl-lab/ndlocr-lite), checks likely recognition errors with AI, and adds a positioned text layer while preserving the appearance of the original pages.

## How it works

1. **Initial OCR.** NDLOCR-Lite detects the layout on CUDA and produces text and coordinates for each line.
2. **Candidate selection.** Rules flag suspicious lines, and a text LLM scans the OCR text from every page in context-aware batches. The two sets are merged by line ID.
3. **Image verification.** A vision model checks candidate lines against crops of the source page and their surroundings. It can take a second look at just the target line. Only accepted replacements are applied. Lines judged unreadable retain their original OCR text.
4. **Searchable PDF generation.** The pipeline applies corrections line by line and overlays invisible text on the page backgrounds. It selects a background based on PDF structure and checks page counts, text extraction, and sample renders.

**Text from every page informs candidate selection, while image-based correction is limited to candidate lines.** The goal is to make scanned documents searchable and keep their original appearance. AI can miss errors or make incorrect changes. The pipeline stops before publishing a PDF if it cannot handle the page backgrounds safely.

## Setup

Tested on Linux Mint 22.1 (x86_64) with Python 3.12, an NVIDIA GeForce RTX 5070 Ti, CUDA 12.8, cuDNN 9, and ONNX Runtime GPU 1.26.0. You need an NVIDIA driver, compatible CUDA libraries, Git, and Bash. Correction requires an OpenAI-compatible API that accepts images. The tested setup used LM Studio with `qwen/qwen3-vl-8b`.

From the repository root:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r PIPELINE/requirements-pipeline.txt
bash scripts/setup_engine.sh
cp -n PIPELINE/pipeline_config.env.example PIPELINE/pipeline_config.env
bash PIPELINE/run_ndlocr_pipeline.sh --check
```

Setup fetches a pinned upstream commit into `.engine/ndlocr-lite` and applies a patch for single-worker recognition and CUDA checks. `--check` verifies the four model checksums and initializes the CUDA sessions. Individual operations may still be placed on the CPU. The pipeline stops if a whole model session falls back to the CPU.

## Running the pipeline

Start the local LM Studio server and check `LLM_BASE_URL` and `LLM_MODEL` in `PIPELINE/pipeline_config.env`. The default endpoint is `http://127.0.0.1:1234/v1`. If authentication is required, set `LLM_API_KEY` in the local configuration file.

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "/path/to/book.pdf"
```

With no PDF arguments, the tool processes PDFs in `INPUT/`. If GPU memory is limited, leave the LM Studio model unloaded during initial OCR. In an interactive run, load it when prompted after OCR. For unattended runs, the model must be available when correction starts.

The default `OUTPUT/` contains `<name>_raw.txt`, `<name>_corrected.txt`, `<name>_corrected.json`, `<name>_corrected.pdf`, and validation and run reports. The source PDF is never overwritten. Intermediate files in `PIPELINE/work/` can be reused with the same input and processing settings. Use a separate output directory to compare results with different settings.

```bash
bash PIPELINE/run_ndlocr_pipeline.sh --work-dir "/path/to/work" --output-dir "/path/to/output" "/path/to/book.pdf"
```

## Data and license

The default API is local. If you configure an external API, it receives OCR text from all pages and image crops around candidate lines. The work directory stores intermediate text, images, and model responses. The launcher sources its configuration as Bash, so use a trusted configuration file.

The pipeline code and documentation in this repository are licensed under **CC BY 4.0**, the same license used by the upstream project. See [LICENSE](LICENSE) and [third-party notices](THIRD_PARTY_NOTICES.md) for upstream attribution, modifications, and the DINOv3 terms that apply to the layout model.
