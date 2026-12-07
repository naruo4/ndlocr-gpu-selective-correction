# Windows 11 ネイティブ CUDA OCR 開発手順

STEP 2 の状態は **実装完了・Windows 実機検証待ち**。QEMU 上の Windows 11 で、GPU パススルーを有効にした状態の PowerShell から実行する。この手順で検証するのは NDLOCR の初期 OCR。LM Studio は不要。

## 依存関係

Windows x64・Python 3.12 向けの wheel を PyPI で確認し、推移依存を含む23パッケージを wheel のみで解決できた。既存の固定バージョンを引き継ぎ、Linux で使われている CUDA の推移依存も Windows 側で固定した。

| Windows で使用するもの | 確認したバージョンや内容 |
| --- | --- |
| ONNX Runtime GPU | 1.26.0、`cp312-win_amd64`。Windows wheel 内のビルド情報は CUDA 12.8.61、cuDNN 9。 |
| CUDA／cuDNN の wheel | cuDNN 9.25.1.1、cuBLAS 12.9.2.10、CUDA Runtime 12.9.79、NVRTC／nvJitLink 12.9.86、cuFFT 11.4.1.4、cuRAND 10.3.10.19。固定 wheel の ZIP 索引で DLL 名を照合した。 |
| 画像・文書・設定 | NumPy 2.5.5、OpenCV headless 4.14.0.94、PyYAML 6.0.4、lxml 6.2.1、Pillow 13.0.0、pypdfium2 5.15.2 に対応する Windows x64 wheel がある。NetworkX 3.7、tqdm 4.70.1、pypdf 7.2.0、ReportLab 5.1.3 は共通 wheel。Windows の tqdm 依存として Colorama 0.4.6 を追加した。 |
| NVIDIA ドライバー | Windows 側で RTX 5070 Ti に対応し、CUDA 12.9 をサポートするドライバーを使う。 `nvidia-smi` が示す CUDA Version はドライバー側の対応上限。 |
| Microsoft Visual C++ | Windows 版 ORT は x64 の Visual C++ v14 ランタイムを使う。`vcruntime140.dll`、`vcruntime140_1.dll`、`msvcp140.dll` が不足する場合は Microsoft の x64 再頒布パッケージを導入する。この導入時に権限昇格を求められる場合がある。 |

CUDA・cuDNN の実行 DLL は専用 venv に導入する。PowerShell の実行ポリシーの変更、CUDA Toolkit 全体の導入、システム PATH の編集は不要。[ORT 1.26.0 wheel](https://pypi.org/project/onnxruntime-gpu/1.26.0/#files)・[ORT の DLL 読み込み](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#preload-dlls)・[Microsoft の x64 ランタイム](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist)・[NVIDIA cuDNN 9.25.1 対応表](https://docs.nvidia.com/deeplearning/cudnn/backend/v9.25.1/reference/support-matrix.html)

## 1. 開発ブランチを取得する

Windows 側のローカルドライブ上に、WSL のチェックアウトと独立した作業ディレクトリを作る。Windows 版の Python 3.12 x64 と Git を用意する。

```powershell
Set-Location $HOME
git clone --config core.autocrlf=false --branch feature/windows-native --single-branch https://github.com/naruo4/ndlocr-gpu-selective-correction.git ndlocr-win-step2
if ($LASTEXITCODE -ne 0) { throw 'Git clone failed' }
Set-Location .\ndlocr-win-step2
git log -1 --oneline
```

## 2. 専用の Python 環境を作る

```powershell
py -3.12 -c "import platform,struct,sys; assert sys.platform=='win32' and platform.machine().upper()=='AMD64' and struct.calcsize('P')==8; print(sys.version)"
if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python 3.12 is required' }
py -3.12 -m venv .venv
if ($LASTEXITCODE -ne 0) { throw 'venv creation failed' }
$Py = (Resolve-Path .\.venv\Scripts\python.exe).Path
```

## 3. Windows 用の依存ライブラリを導入する

```powershell
& $Py -m pip install -r .\PIPELINE\requirements-windows.txt
if ($LASTEXITCODE -ne 0) { throw 'Windows wheel installation failed' }
& $Py -m pip check
if ($LASTEXITCODE -ne 0) { throw 'Python dependency check failed' }
```

## 4. NDLOCR エンジンとモデルを準備する

```powershell
$Engine = Join-Path (Get-Location).Path '.engine\ndlocr-lite'
& $Py -B .\scripts\setup_engine.py --engine-root $Engine
if ($LASTEXITCODE -ne 0) { throw 'NDLOCR engine setup failed' }
git -C $Engine rev-parse HEAD
git -C $Engine hash-object --no-filters src/ocr.py
```

上流コミットは `ba8bb854d7b3f8e904bebc47e710a9ce64ade939`、パッチ適用後の `src/ocr.py` の Git blob は `2bba69f826a03280556ee29f62071b64729e45e1`。セットアップは4モデルの SHA-256 を検証する。

## 5. 四つの CUDA セッションと GPU の状態を確認する

```powershell
nvidia-smi
nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv
& $Py -B .\PIPELINE\ocr_cuda.py --engine-root $Engine --check
if ($LASTEXITCODE -ne 0) { throw 'CUDA model session initialization failed' }
nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv
```

終了コード `0` と `[OK] All four CUDA model sessions initialized. OCR process exited.` が合格。ORT が CUDA と CPU の両プロバイダを列挙するだけでは合格としない。NDLOCR が検出器と3種類の認識器の実セッションで CUDA EP を確認し、実行時フォールバックを無効化する。

## 6. 短い PDF で新規 GPU OCR を実行する

文字が写っている1〜3ページのスキャン PDF を Windows 側の `Documents\ocr-test.pdf` に用意する。別のファイルを使う場合は `$Pdf` の行を変更する。

```powershell
$Pdf = (Resolve-Path (Join-Path $HOME 'Documents\ocr-test.pdf')).Path
$Run = Join-Path (Get-Location).Path ('OUTPUT\windows-cuda-' + [Guid]::NewGuid().ToString('N'))
$Output = Join-Path $Run 'fresh-ocr'
nvidia-smi --query-gpu=driver_version,memory.used --format=csv
& $Py -B .\PIPELINE\ocr_cuda.py --engine-root $Engine --pdf $Pdf --output-dir $Output
if ($LASTEXITCODE -ne 0) { throw 'Fresh CUDA OCR failed' }
Get-ChildItem -LiteralPath $Output
nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv
nvidia-smi --query-gpu=driver_version,memory.used --format=csv
```

`[OK] Fresh CUDA OCR` に続くページ数と行数、出力の `.json`、`.txt`、`_text.pdf` を確認する。このコマンドは既存出力ディレクトリを拒否し、毎回 OCR 子プロセスを起動する。終了後に OCR の Python プロセスが消え、GPU メモリ使用量が開始前の水準に戻ることを確認する。WDDM でプロセス別の GPU メモリが `N/A` の場合は、タスク マネージャーの GPU 専用メモリも確認する。

## 7. CUDA 異常時に停止することを確認する

先に、実行する子プロセスから GPU を隠して初期化エラーを確認する。環境変数は現在の PowerShell セッション内で復元する。

```powershell
$OldVisibleDevices = [Environment]::GetEnvironmentVariable('CUDA_VISIBLE_DEVICES', 'Process')
$NoGpu = Join-Path $Run 'no-gpu'
try {
    $env:CUDA_VISIBLE_DEVICES = '-1'
    & $Py -B .\PIPELINE\ocr_cuda.py --engine-root $Engine --pdf $Pdf --output-dir $NoGpu
    $Status = $LASTEXITCODE
    if ($Status -ne 1) { throw "Expected CUDA failure with exit code 1, got $Status" }
    if (Get-ChildItem -LiteralPath $NoGpu -File) { throw 'Unexpected OCR artifacts' }
} finally {
    [Environment]::SetEnvironmentVariable('CUDA_VISIBLE_DEVICES', $OldVisibleDevices, 'Process')
}
```

`CUDAExecutionProvider failed to initialize` と終了コード `1` を確認する。ORT 自体が一時的に CPU セッションの作成を試みる場合があるが、NDLOCR が CUDA EP のないセッションを拒否して OCR 推論の前に停止する。

次に、専用 venv の cuDNN DLL を一時的に退避して、ファイル名が分かるエラーを確認する。

```powershell
$Dll = Join-Path (Get-Location).Path '.venv\Lib\site-packages\nvidia\cudnn\bin\cudnn64_9.dll'
$Hidden = "$Dll.step2-hidden"
if (!(Test-Path -LiteralPath $Dll -PathType Leaf) -or (Test-Path -LiteralPath $Hidden)) {
    throw 'Unexpected state of the cuDNN DLL'
}
Move-Item -LiteralPath $Dll -Destination $Hidden -ErrorAction Stop
try {
    & $Py -B .\PIPELINE\ocr_cuda.py --engine-root $Engine --check
    $Status = $LASTEXITCODE
    if ($Status -ne 1) { throw "Expected missing DLL failure with exit code 1, got $Status" }
} finally {
    Move-Item -LiteralPath $Hidden -Destination $Dll -ErrorAction Stop
}
& $Py -B .\PIPELINE\ocr_cuda.py --engine-root $Engine --check
if ($LASTEXITCODE -ne 0) { throw 'CUDA check failed after restoring the DLL' }
```

`Missing CUDA 12/cuDNN 9 DLLs` に `cudnn64_9.dll` が表示され、復元後の `--check` が成功することを確認する。

## Linux の検証結果

- STEP 1 の既存38件と追加9件の計47件が成功。Windows 固有の DLL 検索・読み込み順・子プロセス引数はモックでも確認した。
- 空のディレクトリに Python 版セットアップで固定上流を取得し、両パッチと4モデルを検証した。Linux の Bash ラッパーから同じチェックアウトを再利用できた。
- RTX 5070 Ti、ドライバー 595.99.02 で既存の Linux CUI と新しい診断 CLI の `--check` がいずれも成功。新しい CLI で20ページ・376行を新規 OCR し、プロセス終了後の GPU 使用量は開始時と同じ2 MiB。OCR JSON と初期検索可能 PDF の SHA-256 は STEP 1 と一致。生 TXT も既存パイプラインが追記する末尾改行1つを除き一致した。
- 保存応答で元の設定を使う回帰試験では、OCR と Stage 1／2 のキャッシュキーと内容、最終ジョブキー、補正 JSON／TXT／PDF の SHA-256 が STEP 1 と一致。検証済み Stage 3 を次の実行で再利用した。
- Linux の GPU 非公開環境で、初期化エラーが終了コード1となり新規 OCR 成果物が生成されないことを確認した。Windows の実 DLL ロード、実 OCR、失敗時停止、GPU 解放は QEMU 実機で確認する。
