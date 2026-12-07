# NDLOCR-Lite GPU + AI校正パイプライン

[English](README.en.md)

書籍や文書のスキャンPDFを、**文字検索・コピーができるPDFに変換する**非公式ツールです。[国立国会図書館のNDLOCR-Lite v2.0](https://github.com/ndl-lab/ndlocr-lite) によるGPU OCRと、画像入力対応LLMによる選択的な校正を組み合わせています。

複数のPDFをまとめて投入でき、初期OCRからAI校正、検索可能PDFの生成・検証まで一気通貫で実行します。ページの外観を保ち、元のPDFは上書きしません。

- **GPUによる初期OCR**：NVIDIA CUDAを利用して文字認識を加速。
- **必要な箇所に絞ったAI校正**：全ページのOCR本文から怪しい行を探し、その候補と周辺画像をLLMで照合。ページ画像全体を毎回LLMに渡す方式ではありません。
- **ローカル優先**：LM Studioなどを使って校正でき、外部APIへの送信は必須ではありません。
- **GUI・CUI両対応**：同じ処理パイプラインをブラウザ画面からもコマンドラインからも実行可能。
- **中断・再実行**：検証済みの中間成果物を再利用し、不要なOCRや校正の繰り返しを避けます。

## 導入方法を選ぶ

| 環境・用途 | 導入方法 |
| --- | --- |
| Windows 11：手軽に使いたい | [ポータブル版（推奨）](#windows-11-ポータブル版) |
| Linux、またはWindows 11のWSL2を使いたい | [Linux／WSL2のセットアップ](#セットアップ) |
| Windows 11：Python環境を自分で管理したい | [ソースからの導入（上級者向け）](#windows-11-ソースからの導入) |

Windowsネイティブ版ではWSL2は不要です。どの方法でもOCR・AI校正・PDF生成の処理は共通で、GUIとCUIの両方を使えます。

## 動作環境・必要なもの

- Windows 11 x64、Linux x86_64、またはWindows 11 + WSL2（Ubuntu x86_64）。
- NVIDIA GPUと、同梱・指定のCUDA 12系（12.8以降）に対応するNVIDIAドライバー。CUDA Toolkit一式の別途インストールは通常不要です。
- 画像入力対応のOpenAI互換API。ローカルで利用する場合は [LM Studio](https://lmstudio.ai/) と画像入力対応モデルを別途用意します。
- PDF、中間データ、生成物を保存するための十分なディスク空き容量。初回のダウンロード・展開にも数GB必要です。

macOS、AMD・Intel GPU、CPUのみでの実行は対応対象外です。

**動作確認環境：** Linux Mint 22.1、Windows 11ネイティブおよびWSL2（Ubuntu 26.04、Windows環境は仮想マシンにGPUを割り当てて検証）、RTX 5070 Ti（VRAM 16 GB）、Python 3.12、ONNX Runtime GPU 1.26.0、CUDA 12系、cuDNN 9。LM StudioではQwen3-VL-8B、Qwen3.5-4Bを使用しました。他のGPU・モデルでの動作や速度は保証しません。

## Windows 11 ポータブル版

Python、CUDA・cuDNNの実行ライブラリ、VC++ランタイム、日本語フォント、NDLOCR-Liteと4つのOCRモデルを同梱したZIPです（約2.1 GB）。**NVIDIAドライバーとLM Studioは別途必要**です。Python、Git、WSL2、CUDA Toolkit、VC++ランタイムを個別にインストールする必要はありません。

1. [GitHub Releases](https://github.com/naruo4/ndlocr-gpu-selective-correction/releases) の、Windows用ZIPが掲載されているリリースのAssetsから `NDLOCR-Windows-x64.zip` と `SHA256SUMS.txt` をダウンロードします。ZIPがまだ掲載されていない場合は、下記のソース導入手順を利用できます。
2. PowerShellで次を実行し、SHA-256が `SHA256SUMS.txt` の記載と一致することを確認します（Downloadsに保存した場合）。

   ```powershell
   Get-FileHash -LiteralPath "$HOME\Downloads\NDLOCR-Windows-x64.zip" -Algorithm SHA256
   ```

3. エクスプローラーでローカルの書き込み可能なフォルダーに「すべて展開」します。ZIP内の `NDLOCR-Windows-x64` フォルダーを開き、`run_gui.bat` をダブルクリックしてください。
4. ブラウザが自動で開きます。[GUIでの使い方](#guiでの使い方) に進んでください。

管理者権限、システムPATHの変更、PowerShellの実行ポリシー変更は不要です。GUIを起動するだけならPowerShellの操作も必要ありません。詳細は [Windowsポータブル版の導入ガイド](docs/windows-portable.md) を参照してください。

## セットアップ

Linux／WSL2でソースコードから導入する手順です。以下はUbuntu・Linux Mint向けです。

### 1. GPUとOSの準備

**Linux：** NVIDIAドライバーを導入し、端末で `nvidia-smi` を実行してGPUが認識されることを確認します。

**WSL2を使う場合：** Windows側にNVIDIAドライバーを導入し、WSL2が未導入なら管理者PowerShellで次を実行します。

```powershell
wsl --install -d Ubuntu
```

案内に従ってUbuntuを初期設定し、`wsl -l -v` でバージョン2になっていることを確認します。Ubuntuの端末でも `nvidia-smi` を確認してください。**WSL内にはLinux用NVIDIAドライバーをインストールしないでください。** 参照：[MicrosoftのWSL導入ガイド](https://learn.microsoft.com/ja-jp/windows/wsl/install)、[NVIDIA CUDA on WSL](https://docs.nvidia.com/cuda/wsl-user-guide/)。

### 2. リポジトリとPython 3.12の準備

Linux／Ubuntuの一般ユーザーの端末で実行します。

```bash
sudo apt update
sudo apt install -y git curl ca-certificates fonts-noto-cjk
cd ~
git clone https://github.com/naruo4/ndlocr-gpu-selective-correction.git
cd ndlocr-gpu-selective-correction
```

WSL2ではLinux側のホームディレクトリに配置することを推奨します。`fonts-noto-cjk` はPDFの日本語テキストの検索・検証に必要なので省略しないでください。

次のどちらか一方でPython 3.12の仮想環境を作ります。

**Python 3.12が標準パッケージにある場合**（Ubuntu 24.04、Linux Mint 22.xなど）：

```bash
sudo apt install -y python3.12 python3.12-venv
python3.12 -m venv .venv
```

**標準パッケージにない場合**（Ubuntu 26.04など）：[uv](https://docs.astral.sh/uv/getting-started/installation/) を使います。

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
uv venv --python 3.12 --seed .venv
```

### 3. 依存関係・OCRエンジンの導入と起動

リポジトリのルートで、一般ユーザーとして実行します。

```bash
.venv/bin/python -m pip install -r PIPELINE/requirements-pipeline.txt
bash scripts/setup_engine.sh
[ -f PIPELINE/pipeline_config.env ] || cp PIPELINE/pipeline_config.env.example PIPELINE/pipeline_config.env
mkdir -p INPUT
bash PIPELINE/run_ndlocr_pipeline.sh --check
```

必要なCUDA 12・cuDNN 9の実行ライブラリはPython仮想環境に導入されます。NDLOCR-Liteは固定コミットから取得し、パッチを適用して4モデルのSHA-256を確認します。

`[OK] Dependencies, weights and all four CUDA model sessions verified` が表示されればOCRの準備完了です。`--check` ではLM Studioに接続しません。

GUIを起動する場合：

```bash
.venv/bin/python WEBUI/server.py
```

ブラウザで [http://127.0.0.1:7861/](http://127.0.0.1:7861/) を開いてください。WSL2の場合もWindows側のブラウザで開きます。

### 4. LM Studioの設定

導入方式に共通の [校正APIの設定](#校正apiの設定) に進んでください。WSL2からWindows側のLM Studioを利用する場合は接続先に注意してください。

## Windows 11 ソースからの導入

Python環境を自分で管理したい方向けです。ポータブル版のZIPを取得せず、必要な実行依存関係をpipで導入します。Windows版Python 3.12 x64、Git、NVIDIAドライバー、日本語フォント、Visual C++ x64ランタイムを準備してください（不足する場合の [Visual C++ランタイム導入](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist)）。

PowerShellで実行します。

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

各コマンドが正常終了していることを確認します。日本語フォントが不足している場合はWindowsの「日本語補助フォント」を追加してください。CUDA DLLは指定のPython環境から読み込むため、既存のシステムCUDA・cuDNNだけで代替する方式は標準対応していません。

GUIの起動：

```powershell
& $Py -X utf8 -u .\WEBUI\server.py --open-browser
```

ソース版では `.venv` を使用し、ポータブル版用の `run_gui.bat`・`run_cui.bat` は使用しません。上記のPython直接実行ならPowerShellの実行ポリシー変更も不要です。

## 校正APIの設定

### LM Studio（推奨）

1. LM Studioをインストールし、画像入力対応モデルをダウンロードします（例：Qwen3.5-4B、Qwen3-VL-8B）。
2. Developer画面でローカルAPIサーバーを起動します（既定ポート1234）。
3. 実行する環境に応じてAPIのベースURLを指定します。

| 構成 | APIのベースURL |
| --- | --- |
| Windowsネイティブ／Linux：同じOS上でLM Studioを実行 | `http://127.0.0.1:1234/v1` |
| WSL2：ミラーモードでWindows上のLM Studioを利用 | `http://127.0.0.1:1234/v1` |
| WSL2：NATモードでWindows上のLM Studioを利用 | `http://<WindowsホストのIPアドレス>:1234/v1` |
| 別のPC上でLM Studioを実行 | `http://<そのPCのプライベートIP>:1234/v1` |

WSL2のNATモードではUbuntu端末の `ip route show default` の `via` の後ろのIPが通常Windowsホストのアドレスです。同じOS以外から接続する場合はLM Studioの **Serve on Local Network** を有効にし、必要に応じてファイアウォールで接続を許可します。信頼できるLAN内に限定し、外部公開は避けてください。CORSの有効化やWSLのネットワーク方式の変更は不要です。参照：[WSLネットワーク](https://learn.microsoft.com/ja-jp/windows/wsl/networking)、[LM Studioサーバー設定](https://lmstudio.ai/docs/developer/core/server/settings)。

モデルIDの既定値は `auto` です。OCR終了後、ロード済みの画像入力対応モデルが1つだけならそれを使います。複数の画像対応モデルをロードしている場合は使用したいものだけを残してください。

### 外部のOpenAI互換API

LM Studio以外の画像入力対応OpenAI互換APIも利用できます。GUIでは **外部のOpenAI互換API** を選び、HTTPSのベースURL（通常は `/v1` まで）、正確なモデルID、必要に応じてAPIキーを指定し、外部送信に同意します。`auto` はLM Studio向けです。

外部APIには全ページのOCR本文と校正候補の切り抜き画像が送信されます。利用規約、著作権、個人情報、機密情報の取り扱いを確認し、送信できる文書に限って利用してください。ローカルAPIを使う場合も、接続先を確認してください。

## GUIでの使い方

各導入手順からGUIを起動し、[http://127.0.0.1:7861/](http://127.0.0.1:7861/) を開きます（画面は日本語です）。

1. **GPU・動作環境を確認** を押します。日本語フォントと4つのCUDAモデルセッションの初期化を確認できます。
2. **校正API・OCR・保存先の設定** からベースURL・モデルID等を指定します。ロード済みモデルがある状態なら **APIの接続を確認** で接続先とモデルを確認できます。OCR解像度の既定は300 DPI、保存先の既定は `OUTPUT/` です。
3. LM StudioのモデルをアンロードしてGPUメモリを空け、PDFを選択またはドラッグ＆ドロップして **処理を開始** を押します（最大100件、1件4 GiB）。
4. **LM Studioの準備待ち** になったら、LM Studioで画像入力対応モデルをロードして **再開** を押します。外部APIの場合は指定したAPIに接続して処理を進めます。
5. 完了後、PDFごとの結果・検証レポートを確認し、補正PDFやテキストを取得します。

**設定はジョブ開始時に確定します。** 接続先やモデルIDなどを変更したい場合は、現在のジョブを中断してから、新しいジョブを開始してください。再開・同じ設定で再実行では元の設定が使われます。

ブラウザを閉じても処理は続き、同じURLを開けば進捗・履歴を確認できます。中断後は **同じ設定で再実行** で利用可能なチェックポイントを再利用できます。PDF生成・検証中に中断した場合、そのPDFの処理が完了した時点で停止します。

GPU処理の重複を避けるため、別のジョブの実行中はその終了を待つか中断してから開始してください。GUIはローカルホストで待ち受けます。既定ポートが使用中なら、起動コマンドに `--port 7862` などを付けられます。

## CUIでの使い方

各導入方法のルートフォルダーから実行してください。引数なしで `INPUT/` 内のPDFをまとめて処理し、PDFのパスを指定して個別処理することもできます。

| 環境 | GPU診断 | 実行 |
| --- | --- | --- |
| Windows ポータブル（PowerShell） | `.\run_cui.bat --check` | `.\run_cui.bat` |
| Windows ソース（PowerShell） | `& .\.venv\Scripts\python.exe -X utf8 -u .\PIPELINE\pipeline_windows.py --check` | `& .\.venv\Scripts\python.exe -X utf8 -u .\PIPELINE\pipeline_windows.py` |
| Linux／WSL2（Bash） | `bash PIPELINE/run_ndlocr_pipeline.sh --check` | `bash PIPELINE/run_ndlocr_pipeline.sh` |

WSL2の入力フォルダーをWindowsのエクスプローラーで開くには、Ubuntu端末で `explorer.exe "$(wslpath -w "$PWD/INPUT")"` を実行します。

PDFを個別に指定する例：

```powershell
.\run_cui.bat "C:\Documents\book.pdf"
```

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "/path/to/book.pdf"
```

`--work-dir` と `--output-dir` で中間データと成果物の保存先を指定できます。個別に指定したPDFは元の場所から処理されます。GPUメモリに余裕がなければ初期OCR中はLLMをアンロードし、端末の案内に従ってロード・再開してください。非対話実行時は校正開始までにモデルを利用可能にする必要があります。

**CUIの設定ファイル：**

- Linux／WSL2：`PIPELINE/pipeline_config.env.example` を `PIPELINE/pipeline_config.env` にコピーし、`LLM_BASE_URL`、`LLM_MODEL` などを設定します。Bashで読み込むため、信頼できる設定ファイルのみ使用してください。
- Windows：`PIPELINE/pipeline_config.windows.toml.example` を `PIPELINE/pipeline_config.windows.toml` にコピーして設定します。環境変数がTOMLの設定に優先します。APIキーはTOMLに記載せず、必要に応じてPowerShellの環境変数 `LLM_API_KEY` に設定します。
- 外部APIを使う場合は正確なモデルIDを指定します。`LLM_REASONING_EFFORT=none` に非対応のAPIでは設定を空にするか、設定ファイルの該当行をコメントアウトしてください。Linux側でAPIキーを設定ファイルに保存する場合は `chmod 600 PIPELINE/pipeline_config.env` で閲覧を制限してください。

GUIの設定は画面で行い、CUI用の設定ファイルとは別です。

## 成果物と再実行

通常は `OUTPUT/` に以下が保存されます。

| ファイル | 内容 |
| --- | --- |
| `<名前>_corrected.pdf` | 原本の見た目を保った検索可能PDF |
| `<名前>_raw.txt` | 初期OCRの本文 |
| `<名前>_corrected.txt` | AI校正後の本文 |
| `<名前>_corrected.json` | 位置情報を含む校正済みOCRデータ |
| `<名前>_validation_report.txt` | 校正の適用結果とPDF検証レポート |
| `<名前>_pipeline_report.json` | パイプラインの実行・出力情報 |

元のPDFは削除・上書きしません。既存の成果物と競合する場合は別フォルダーに保存します。中間成果物は `PIPELINE/work/`、GUIのアップロード・ジョブ履歴は `.webui/` に保存されます。

入力内容・モデル・設定・依存関係などが一致すれば、検証済みの初期OCRや校正結果を再利用します。変更された条件に関係する処理のみ再実行し、保存先だけの変更なら検証済み成果物を再利用できます。中間データを削除すると再利用できなくなるので、処理中は削除しないでください。

## 処理の仕組み

1. **初期OCR（NDLOCR-Lite）**：CUDAでレイアウト検出と行の文字認識を実行し、OCR本文・座標・認識情報を取得します。4モデルのCUDA初期化を確認し、モデルセッション全体がCPUへフォールバックした場合は停止します（個別の演算はCPUに配置される場合があります）。
2. **候補抽出（独自Stage 0・1）**：認識信頼度などのルールで怪しい行を抽出し、LLMでも全ページのOCR本文を文脈付きでバッチ解析します。両方の候補を行単位で統合します。
3. **画像による校正（独自Stage 2）**：候補行の座標から元画像を切り出し、画像入力対応LLMで原文と照合します。必要に応じて対象行だけで再確認し、採用した修正のみ反映します。
4. **PDF生成・検証（独自Stage 3）**：ページの背景を選び、校正後の不可視テキスト層を重ねます。ページ数、文字の抽出・検索、描画サンプルを検証し、合格したPDFを成果物として保存します。

全ページの本文から疑わしい箇所を探し、画像入力を使う校正を候補行に限定することで、ページ全体を毎回画像として解析するよりもLLMへの画像入力を減らす設計です。速度はPDFの構造、CPU・GPU、候補数、利用するLLMによって異なります。

## 対応PDFと注意事項

- 主な対象は書籍や文書のスキャン画像PDFです。既存の不可視OCRテキスト層を安全に取り除ける場合や、主要画像からページ背景を復元できる場合も処理できます。
- 可視テキスト・複雑なベクター要素を含むPDF、暗号化PDFなどは対象外または失敗することがあります。安全な背景を確保できない場合はPDF出力を停止し、校正済みTXT・JSONなどの中間結果を保持します。
- AIは誤認識を見落としたり誤修正したりすることがあります。判読不能または再試行後も未判定の行には元のOCRテキストを残します。検証は検索性・外観を確認するものであって、認識精度を保証するものではありません。
- API通信やPDF検証に失敗した場合は結果を正常な成果物として公開せず、中間データを利用した再実行が可能です。
- アルファ版です。元のPDFは必ず保管し、生成物を確認してください。

## 更新・トラブルシューティング

- **CUDA診断に失敗する：** `nvidia-smi` でGPUを確認してください。表示されるCUDA Versionはドライバーの対応上限で、パイプラインが使うCUDAランタイムのバージョンではありません。ポータブル版ではZIPを完全に展開したか、ソース版では指定の仮想環境に依存ライブラリが入っているか確認してください。
- **LM Studioに接続できない：** LM Studioのサーバー起動、APIのベースURL、モデルのロード状態を確認してください。WSL2のNATモードでは `127.0.0.1` は通常WSL自身を指します。GUIでは設定変更後に新しいジョブを開始してください。
- **更新する：** ポータブル版は新しいZIPを別フォルダーに展開することを推奨します（旧フォルダーの入力・成果物・設定・履歴は自動移行されません）。ソース版はリポジトリを更新し、利用するOSの依存関係導入・エンジンセットアップ・GPU診断を必要に応じて再実行してください。既存の入力・出力・設定・キャッシュは削除する必要はありません。

## データとライセンス

ローカルAPIが既定です。指定したAPIにはOCR本文と候補行周辺の画像を渡します。外部APIの利用時は前述の送信内容に注意してください。作業フォルダーとGUI履歴にも文書の本文・画像・モデル応答が保存されるので、取り扱いに注意してください。GUIに入力したAPIキーはジョブ履歴に保存されず、再実行時に必要に応じて再入力します。

自作のパイプラインと文書は **CC BY 4.0** です。NDLOCR-Liteの著作者は国立国会図書館です。本プロジェクトは非公式で、上流のCUDA実行機能を利用し、CUDAセッション確認、行認識の1ワーカー化、PDFium v5対応のパッチを適用しています。OCRモデル、同梱DLL・ライブラリ、フォントなどにはそれぞれの利用・配布条件が適用されます。

- [LICENSE](LICENSE)
- [第三者のライセンス・帰属表示](THIRD_PARTY_NOTICES.md)（上流、DINOv3、Windowsポータブル版の同梱物を含む）
- [Windowsポータブル版の詳細・ビルド手順](docs/windows-native-step5.md)
- [OS間の比較・検証結果](docs/windows-native-step6.md)
