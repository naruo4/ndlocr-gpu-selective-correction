# NDLOCR-Lite GPU + AI校正パイプライン

[English](README.en.md)

書籍などのスキャンPDFを、検索・コピーできるPDFに変換する非公式のコマンドラインツールです。[国立国会図書館のNDLOCR-Lite v2.0](https://github.com/ndl-lab/ndlocr-lite) にあるCUDA実行機能を使い、誤認識の可能性がある行をAIで照合します。元ページの見た目を保ちながら、位置情報付きの検索用テキスト層を生成します。

## はじめかた

**Windows 11 ネイティブ版**。ポータブル ZIP を展開し、`run_gui.bat` を起動します。NVIDIA ドライバーと LM Studio を用意してください。[Windows 11 の導入手順](docs/windows-portable.md)

**Linux／WSL2**。仮想環境を用意して既存の Bash CUI または Web GUI を起動します。[Linux／WSL2 のセットアップ](#セットアップ)

## 処理の流れ

1. **初期OCR**。NDLOCR-LiteがCUDA上でレイアウトを検出し、行ごとのテキストと位置を取得します。
2. **候補抽出**。ルールで疑わしい行を拾い、テキストLLMが全ページのOCR本文をページの文脈付きでバッチ解析します。両方の候補を行IDで統合します。
3. **画像照合**。画像対応モデルに候補行と周辺の切り抜きを渡し、原文画像と照合します。必要に応じて対象行だけで再確認します。確定した修正だけを反映し、判読できない行は元のOCRテキストを保持します。
4. **検索可能PDFの生成**。修正を行単位で適用し、ページの背景に不可視のテキスト層を重ねます。PDFの構成に応じて背景を選び、ページ数、テキスト抽出、描画サンプルを検証します。

**全ページのテキストで文脈を確認し、画像を使う校正は候補行に絞る**のが、このパイプラインの特徴です。検索性と原本の見た目を両立することを目指しています。AIによる見落としや誤修正はあり得ます。個別の行で再試行後も有効な応答を得られなければ、元のOCRテキストを残し、検証レポートに未判定行として記録します。APIとの通信が失敗した場合や、検索・描画の検証を通らない場合は停止します。

## Linux／WSL2 の対応環境

- Linux（x86_64）または Windows 11 + WSL2（Ubuntu、x86_64）。WindowsではOCRパイプラインをWSL2側、LM StudioをWindows側で実行できます。macOS、AMD・Intel GPU、CPUのみの実行は対象外です。
- NVIDIA GPUとCUDA 12.8以降のCUDA 12系に対応するNVIDIAドライバー。
- Python 3.12、Git、Bash、モデル・依存ライブラリを取得するためのインターネット接続。
- 画像入力対応のOpenAI互換API（例：[LM Studio](https://lmstudio.ai/)）。

動作確認環境：Linux Mint 22.1およびWindows 11 + WSL2（Ubuntu 26.04、仮想マシン内で検証）、RTX 5070 Ti（16 GB）、Python 3.12、ONNX Runtime GPU 1.26.0、CUDA 12系、cuDNN 9。LM Studioでは Qwen3-VL-8B、Qwen3.5-4B で確認しています。他のGPUやモデルでの性能・動作は保証しません。

## セットアップ

### 1. GPUとOSの準備

**Linux：** NVIDIAドライバーを導入し、端末で `nvidia-smi` を実行してGPUが認識されていることを確認してください。

**Windows 11：** Windows側にNVIDIAドライバーをインストールします。WSL2が未導入の場合は管理者権限のPowerShellで次を実行し、案内に従って再起動・Ubuntuの初期設定を行います。

```powershell
wsl --install -d Ubuntu
```

PowerShellの `wsl -l -v` でUbuntuがバージョン2になっていることを確認します。以降のコマンドはUbuntuの端末で実行してください。WSL内でも `nvidia-smi` でGPUを確認します。**WSL側にLinux用NVIDIAドライバーはインストールしないでください。** 詳細は [MicrosoftのWSL導入ガイド](https://learn.microsoft.com/ja-jp/windows/wsl/install) と [NVIDIA CUDA on WSL](https://docs.nvidia.com/cuda/wsl-user-guide/) を参照してください。

CUDA 12系・cuDNN 9の実行用ライブラリは、下記のPython依存関係と一緒に仮想環境へ導入します。通常、CUDA Toolkit一式を別途インストールする必要はありません。`nvidia-smi` のCUDA Version表示はドライバーの対応バージョンであり、実際に使用するCUDAランタイムのバージョンとは異なります。

### 2. リポジトリとPython 3.12の準備

Ubuntu・Linux MintまたはWSL2の一般ユーザーの端末で実行します（他のLinuxディストリビューションではパッケージ管理コマンドを読み替えてください）：

```bash
sudo apt update
sudo apt install -y git curl ca-certificates fonts-noto-cjk
cd ~
git clone https://github.com/naruo4/ndlocr-gpu-selective-correction.git
cd ndlocr-gpu-selective-correction
```

WSL2ではLinux側のホームディレクトリ（`~`）への配置を推奨します。

`fonts-noto-cjk` は日本語のPDFテキスト層の検索・検証に必要です。省略するとPDF出力の検証に失敗する場合があるため、WSL2を含むすべての導入環境で日本語フォントを用意してください。

**Python 3.12が利用できる場合**（例：Ubuntu 24.04、Linux Mint 22.x）：

```bash
sudo apt install -y python3.12 python3.12-venv
python3.12 -m venv .venv
```

**Python 3.12が標準パッケージにない場合**（例：Ubuntu 26.04）は、[uv](https://docs.astral.sh/uv/getting-started/installation/) でPython 3.12を用意します。上のPython導入コマンドとどちらか一方を実行してください。

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
uv venv --python 3.12 --seed .venv
```

### 3. 依存関係とOCRエンジンの導入

リポジトリのルートで、一般ユーザーとして実行します。

```bash
.venv/bin/python -m pip install -r PIPELINE/requirements-pipeline.txt
bash scripts/setup_engine.sh
[ -f PIPELINE/pipeline_config.env ] || cp PIPELINE/pipeline_config.env.example PIPELINE/pipeline_config.env
mkdir -p INPUT
bash PIPELINE/run_ndlocr_pipeline.sh --check
```

セットアップは固定コミットのNDLOCR-Liteを `.engine/ndlocr-lite` に取得し、CUDAチェック、認識処理の1ワーカー化、pypdfium2 v5対応パッチを適用します。モデルも取得しSHA-256を確認します。初回はダウンロードに時間がかかり、数GBの空き容量が必要です。

`--check` は依存ライブラリ、モデルのハッシュ、4つのCUDAモデルセッションの初期化を確認します。`[OK] Dependencies, weights and all four CUDA model sessions verified` が出ればOCRの準備は完了です。個別の演算はCPUに配置される場合がありますが、モデルセッション全体がCPUへフォールバックした場合は停止します。この確認ではLM Studioに接続しません。

### 4. LM Studioの設定

1. LM Studioをインストールし、画像入力対応モデル（例：Qwen3.5-4B、Qwen3-VL-8B）をダウンロードします。
2. Developer画面からローカルAPIサーバーを起動します（既定ポート：1234）。
3. `PIPELINE/pipeline_config.env` の `LLM_BASE_URL` を実際のサーバーに合わせます。

| 実行環境 | 接続先 |
| --- | --- |
| 同じLinux環境でLM Studioを実行 | `http://127.0.0.1:1234/v1`（既定値） |
| WSL2からWindowsのLM Studioへ接続（ミラーモード） | `http://127.0.0.1:1234/v1` |
| WSL2からWindowsのLM Studioへ接続（NATモード） | `http://<WindowsホストのIPアドレス>:1234/v1` |

WSL2がNATモードの場合は、Ubuntu端末で `ip route show default` を実行し、通常は `via` の後ろにあるWindowsホストのIPアドレスを使用します。LM Studioの **Serve on Local Network** を有効にし、必要な場合に限りWindowsファイアウォールでWSLからの接続を許可してください。信頼できるネットワークに限定し、外部公開は避け、必要に応じAPIトークン認証を有効にします。ブラウザからのアクセスではないためCORSの有効化は不要です。ネットワークモードを変更する必要はありません。詳しくは [MicrosoftのWSLネットワークガイド](https://learn.microsoft.com/ja-jp/windows/wsl/networking) と [LM Studioのサーバー設定](https://lmstudio.ai/docs/developer/core/server/settings) を参照してください。

接続確認（URLは実際の接続先に置き換えてください。認証を有効にした場合はBearerトークンを付けます）：

```bash
curl --fail --max-time 10 http://127.0.0.1:1234/v1/models
```

既定の `LLM_MODEL=auto` は、OCR完了後のハンドオフ時にLM Studioのロード済み画像入力対応モデルを1つ選びます。複数の画像対応モデルがロードされている場合は、使用する1つだけを残してください。他のOpenAI互換APIを使用する場合は `LLM_BASE_URL`（通常は `/v1` まで）と正確な `LLM_MODEL` を設定します。認証が必要なら設定ファイルに `export LLM_API_KEY="実際のAPIトークン"` を追記し、`chmod 600 PIPELINE/pipeline_config.env` で他のユーザーからの読み取りを制限してください。既定の `LLM_REASONING_EFFORT=none` に対応しないAPIでは、この設定行をコメントアウトしてください。

## 実行と生成物

PDFファイルを `INPUT/` に置き、リポジトリのルートで実行します。

```bash
bash PIPELINE/run_ndlocr_pipeline.sh
```

WindowsのエクスプローラーからWSL側の入力フォルダを開くには、Ubuntu端末で `explorer.exe "$(wslpath -w "$PWD/INPUT")"` を実行します。PDFを個別指定する場合は次のように実行します。

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "/path/to/book.pdf"
```

引数を省略すると `INPUT/` 内のPDFを処理します。GPUメモリに余裕がなければ、初期OCR中はLM Studioのモデルをアンロードし、対話モードでOCR終了後の案内が出たときにロードしてください。非対話実行では、校正開始時にモデルが利用できる必要があります。

通常は `OUTPUT/` に `<名前>_raw.txt`、`<名前>_corrected.txt`、`<名前>_corrected.json`、`<名前>_corrected.pdf` と検証・実行レポートを出力します。原本PDFは上書きしません。中間結果は `PIPELINE/work/` に残ります。初期OCRの結果、候補抽出と画像校正で得たAIの応答を個別に保存し、同じ入力と条件なら自動で再利用します。保存先だけを変更しても処理をやり直す必要はありません。同じ名前の既存結果がある場合は、実行ごとに別のサブフォルダへ保存します。出力先は明示的に指定することもできます。依存関係やOCR条件を変更すると、該当する中間処理を再実行します。

```bash
bash PIPELINE/run_ndlocr_pipeline.sh --work-dir "/path/to/work" --output-dir "/path/to/output" "/path/to/book.pdf"
```

## ローカルWeb UI

上記の手順でPython環境とOCRエンジンをセットアップし、リポジトリのルートで次を実行します。GUI用の追加パッケージはありません。

```bash
.venv/bin/python WEBUI/server.py
```

ブラウザで [http://127.0.0.1:7861/](http://127.0.0.1:7861/) を開きます。ポートが使用中の場合は `--port 7862` のように指定し、端末に表示されたURLを開いてください。

1. **GPU・動作環境を確認**で、日本語フォントと4つのCUDAモデルセッションを確認します。
2. LM Studioのモデルをアンロードし、PDFを1件以上選択して**処理を開始**します。DPIの既定は300、保存先の既定は `OUTPUT/` です。
3. **LM Studioの準備待ち**になったら、画像入力対応モデルをロードし、**再開**を押します。既定の `auto` はロード済みの画像入力対応モデルが1つの場合に使えます。
4. PDFごとの結果と検証レポートを確認します。未判定行がある場合は元のOCRテキストが保持されます。

ブラウザを閉じても処理は続き、同じURLを開くとジョブの履歴と状態を確認できます。中断したジョブは**同じ設定で再実行**すると利用可能なチェックポイントを再利用します。PDF生成・検証中の中断は、そのPDFの処理が終わったあとに反映されます。

アップロードしたPDFとジョブ履歴は `.webui/` に、処理の中間成果物は `PIPELINE/work/` に保存されます。これらにはPDFの本文や画像が含まれます。**校正API・OCR・保存先の設定**から、ベースURL、モデルID、必要に応じてAPIキーを指定できます。LM Studioが別の端末や仮想マシンで稼働している場合は、**LM Studio（ローカル・LAN）**を選び、`http://192.168.122.209:1234/v1` のようにプライベートIPを指定してください。OCRテキストと校正候補の切り抜き画像は指定した接続先に送られます。外部のOpenAI互換APIを使う場合は、HTTPSのベースURLと画像入力対応モデルのIDを指定し、送信内容を確認してください。外部APIにはOCRテキストと校正候補の切り抜き画像を送ります。画面に入力したAPIキーはジョブ履歴に保存されず、再実行時に再入力します。

## 対応PDFと制約

- 主な対象は書籍や文書のスキャン画像PDFです。既に不可視のOCRテキスト層があるPDFは、その層を安全に取り除けるか、各ページの主要画像を使って背景を再構成できる場合に処理します。
- 可視テキスト・複雑なベクター要素を含むPDF、暗号化PDFなどは対象外または処理に失敗する場合があります。元の見た目を保った背景を確保できない場合はPDF出力を停止し、校正済みTXT・JSONなどの中間結果は `PIPELINE/work/` に保持します。
- AIは認識誤りをすべて修正するものではありません。出力のPDF検証は検索性と外観の確認であり、文章の正確性を保証するものではありません。
- 本プロジェクトはアルファ版です。実行速度はCPU、GPU、入力PDF、使用するAIモデルによって異なります。

## データとライセンス

既定ではローカルのAPIを使います。外部APIを指定すると、全ページのOCRテキストと候補行周辺の画像が指定先に送信されます。中間データには本文、画像、モデルの応答が含まれます。設定ファイルはBashで読み込むため、信頼できる設定を使ってください。

本リポジトリの自作パイプラインと文書は、上流と同じ **CC BY 4.0** で提供します。上流への帰属、変更点、レイアウトモデルに適用されるDINOv3の利用条件は [LICENSE](LICENSE) と [第三者のライセンス・帰属表示](THIRD_PARTY_NOTICES.md) を参照してください。
