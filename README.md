# NDLOCR-Lite GPU + AI校正パイプライン

[English](README.en.md)

書籍などのスキャンPDFを、検索・コピーできるPDFに変換する非公式のコマンドラインツールです。[国立国会図書館のNDLOCR-Lite v2.0](https://github.com/ndl-lab/ndlocr-lite) にあるCUDA実行機能を使い、誤認識の可能性がある行をAIで照合します。元ページの見た目を保ちながら、位置情報付きの検索用テキスト層を生成します。

## 処理の流れ

1. **初期OCR**。NDLOCR-LiteがCUDA上でレイアウトを検出し、行ごとのテキストと位置を取得します。
2. **候補抽出**。ルールで疑わしい行を拾い、テキストLLMが全ページのOCR本文をページの文脈付きでバッチ解析します。両方の候補を行IDで統合します。
3. **画像照合**。画像対応モデルに候補行と周辺の切り抜きを渡し、原文画像と照合します。必要に応じて対象行だけで再確認します。確定した修正だけを反映し、判読できない行は元のOCRテキストを保持します。
4. **検索可能PDFの生成**。修正を行単位で適用し、ページの背景に不可視のテキスト層を重ねます。PDFの構成に応じて背景を選び、ページ数、テキスト抽出、描画サンプルを検証します。

**全ページのテキストで文脈を確認し、画像を使う校正は候補行に絞る**のが、このパイプラインの特徴です。検索性と原本の見た目を両立することを目指しています。AIによる見落としや誤修正はあり得ます。個別の行で再試行後も有効な応答を得られなければ、元のOCRテキストを残し、検証レポートに未判定行として記録します。APIとの通信が失敗した場合や、検索・描画の検証を通らない場合は停止します。

## セットアップ

検証環境は Linux Mint 22.1（x86_64）、Python 3.12、NVIDIA GeForce RTX 5070 Ti、CUDA 12.8系、cuDNN 9、ONNX Runtime GPU 1.26.0です。NVIDIAドライバーと互換性のあるCUDAライブラリ、Git、Bashが必要です。校正には画像入力対応のOpenAI互換APIを使います。LM Studioの `qwen/qwen3-vl-8b` で確認しています。

リポジトリのルートで以下を実行します。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r PIPELINE/requirements-pipeline.txt
bash scripts/setup_engine.sh
cp -n PIPELINE/pipeline_config.env.example PIPELINE/pipeline_config.env
bash PIPELINE/run_ndlocr_pipeline.sh --check
```

セットアップは上流の固定コミットを `.engine/ndlocr-lite` に取得し、認識処理を1ワーカーに制限する変更、CUDAチェック、pypdfium2 v5対応パッチを適用します。`--check` は4つのモデルのSHA-256を確認してCUDAセッションを初期化します。個別の演算がCPUに配置される場合があります。モデルセッション全体がCPUへフォールバックしたときは停止します。

既存環境からpypdfium2 v5へ更新する場合も、依存関係のインストールと `bash scripts/setup_engine.sh` を再実行してください。旧パッチだけを適用したエンジンにはv5対応パッチを追加します。PDFiumのバージョンが変わるため、初期OCRと後続の処理は新しいキャッシュで実行します。既存の出力・中間結果は削除しません。

## 実行と生成物

LM Studioのローカルサーバーを起動します。既定の `LLM_MODEL=auto` では、初期OCRの後にロード済みの画像入力対応モデルを1つ選びます。対応モデルが複数ロードされているときは、使うモデルを1つだけ残してください。既定の接続先は `http://127.0.0.1:1234/v1` です。他のOpenAI互換APIでは `PIPELINE/pipeline_config.env` にモデルIDを設定します。認証が必要な場合は `LLM_API_KEY`、思考モードを切る場合はAPIが対応していれば `LLM_REASONING_EFFORT=none` を設定します。

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "/path/to/book.pdf"
```

引数を省略すると `INPUT/` 内のPDFを処理します。GPUメモリに余裕がなければ、初期OCR中はLM Studioのモデルをアンロードし、対話モードでOCR終了後の案内が出たときにロードしてください。非対話実行では、校正開始時にモデルが利用できる必要があります。

通常は `OUTPUT/` に `<名前>_raw.txt`、`<名前>_corrected.txt`、`<名前>_corrected.json`、`<名前>_corrected.pdf` と検証・実行レポートを出力します。原本PDFは上書きしません。中間結果は `PIPELINE/work/` に残ります。初期OCRの結果、候補抽出と画像校正で得たAIの応答を個別に保存し、同じ入力と条件なら自動で再利用します。保存先だけを変更しても処理をやり直す必要はありません。同じ名前の既存結果がある場合は、実行ごとに別のサブフォルダへ保存します。出力先は明示的に指定することもできます。 旧方式の作業フォルダから更新した場合は、新方式のキャッシュを作る初回に再処理が必要です。

```bash
bash PIPELINE/run_ndlocr_pipeline.sh --work-dir "/path/to/work" --output-dir "/path/to/output" "/path/to/book.pdf"
```

## データとライセンス

既定ではローカルのAPIを使います。外部APIを指定すると、全ページのOCRテキストと候補行周辺の画像が指定先に送信されます。中間データには本文、画像、モデルの応答が含まれます。設定ファイルはBashで読み込むため、信頼できる設定を使ってください。

本リポジトリの自作パイプラインと文書は、上流と同じ **CC BY 4.0** で提供します。上流への帰属、変更点、レイアウトモデルに適用されるDINOv3の利用条件は [LICENSE](LICENSE) と [第三者のライセンス・帰属表示](THIRD_PARTY_NOTICES.md) を参照してください。
