# Windows ネイティブ対応 STEP 0 調査報告

## 1. main と計画の照合

2026年12月7日に GitHub の比較 API で確認し、`main` と計画の基準 `623bd3cfab2c7a73445efb5e6714f30c0a6023e3` の差分はゼロだった。[基準コミット](https://github.com/naruo4/ndlocr-gpu-selective-correction/commit/623bd3cfab2c7a73445efb5e6714f30c0a6023e3)

## 2. 専用の作業環境

`/home/cynthia/ndlocr-lite-v2/ndlocr-gpu-selective-correction-windows` に独立したクローンを作成し、照合済みのコミットからローカルの `feature/windows-native` を作成した。元の作業コピーのブランチは `feature/web-ui`。専用の Python 3.12 仮想環境を作り、既存環境のインストール済みパッケージと固定エンジンを独立したコピーとして配置した。検証ログ・生成物は新しいクローンの `OUTPUT/step0/` に置いた。

## 3. リポジトリ、NDLOCR パッチ、既存テストの調査

| 対象 | 現行の役割 |
| --- | --- |
| `PIPELINE/` | Bash 起動スクリプトと CUI 表示、共通パイプライン、設定例、Linux 依存の固定一覧。共通パイプラインが OCR を子プロセスに分離し、その終了を待ってから LM Studio への引き継ぎと Stage 0〜3 を実行する。 |
| `PIPELINE/stages/` | Stage 0 はルール抽出、Stage 1.4 はルールと LLM の候補を統合、Stage 2 は画像を元に校正を判定、Stage 3 は決定済み修正を反映し PDF を生成・検証する。PDFium の読取と LLM 応答からの API キー伏字処理に共通モジュールがある。 |
| `WEBUI/` | ループバック HTTP サーバー、ブラウザー UI、共通パイプラインを起動するワーカー。進捗、LM Studio 待機、再開、中断、再実行、成果物配信を扱う。 |
| `scripts/`、`patches/` | 固定上流の取得、既知の状態からのパッチ適用、4モデルの SHA-256 検証。 |
| `tests/` | 6ファイル、32ケース。CUDA 検索パス、出力の保護、PDFium 描画・切り出し・検索可能 PDF、校正時の復旧、チェックポイント、Web GUI の入力・進捗・ワーカーを検証する。GPU と実際の LM Studio は別途検証する。 |
| ルート文書 | 日英 README に Linux・WSL2 の手順があり、ライセンスと第三者通知に上流コード・モデルの条件が記載されている。 |

上流は `ndl-lab/ndlocr-lite` の `ba8bb854d7b3f8e904bebc47e710a9ce64ade939` に固定されている。別の未適用コピーでセットアップを実行し、パッチ適用後の `src/ocr.py` の Git blob が `2bba69f826a03280556ee29f62071b64729e45e1` に一致することと、個別のモデル SHA-256 を確認した。[上流の固定コミット](https://github.com/ndl-lab/ndlocr-lite/tree/ba8bb854d7b3f8e904bebc47e710a9ce64ade939)

| パッチ・関数 | 内容 |
| --- | --- |
| [CUDA パッチ](../patches/ndlocr-lite-v2-cuda.patch) / 適用後 `src/ocr.py:658,725,731,753,1644,1669` | `process_cascade()` の認識ワーカーを1本に固定。`require_cuda_session()` が detector と3種類の recognizer のセッションで CUDA EP を確認し、実行時の ORT フォールバックを無効化する。`main()` の `--check-device` は4セッションを生成して終了する。 |
| [PDFium 5 パッチ](../patches/ndlocr-lite-v2-pdfium5.patch) / 適用後 `src/ocr.py:1309,1358–1370` | `process_pdf_documents()` のページ描画を PDFium 5 API に合わせ、RGB 画素をコピーしてから bitmap と page を閉じる。 |
| 上流 `src/deim.py:39–49`、`src/parseq.py:30–43` | `create_session()` が CUDA と CPU の順で EP を指定する。CUDA 初期化エラー後に ORT が CPU セッションの生成を試す場合でも、CUDA EP がないセッションは独自パッチが拒否する。CUDA セッション内の演算単位の CPU 配置は現行と同じ扱い。 |

## 4. Windows 依存箇所

行番号は `623bd3c` 時点。上流の参照行は上記パッチ適用後。

| 種別 | ファイル・関数・行 | 現状と実装予定 |
| --- | --- | --- |
| 起動・設定 | `PIPELINE/run_ndlocr_pipeline.sh:1–41`、`PIPELINE/pipeline_config.env.example:4–6`、`PIPELINE/pipeline_console.py:42–45` | CUI 起動が Bash、`source`、`.venv/bin/python`、TTY の `read` に依存。Windows ランチャーで引数、作業ディレクトリ、設定、終了コード、対話時の挙動を共通 CUI に渡す。既存の Bash 設定の読み込みは Linux・WSL2 の起動経路で維持する。 |
| エンジン配備 | `scripts/setup_engine.sh:1–54,56–78`、上流 `src/model_download.py:38–46,56–85` | Bash、GNU `mv -nT`、Git、モデルのハードリンクと一時ファイルに依存。上流ダウンローダーには Windows キャッシュ分岐がある。開発時の固定コミット・パッチ適用と、配布時の組み込んだエンジン・モデルの照合を用意する。 |
| CUDA DLL | `PIPELINE/requirements-pipeline.txt:1–16`、`PIPELINE/ndlocr_pipeline.py:295–340,497–512,948–957` の `system_preflight()`、`cuda_env()`、`main()` | 現行は Linux の wheel ディレクトリと `/usr/local/cuda*` を `LD_LIBRARY_PATH` に追加する。Windows では同世代の CUDA・cuDNN・MSVC DLL のアプリ内解決を OCR 子プロセスに適用し、`--check` と実 OCR の両経路から同じ4セッションの条件を検証する。 |
| 出力・キャッシュの排他 | `PIPELINE/ndlocr_pipeline.py:6,429–435,967–970,1031–1039` の `lock_directory()`、`main()`、`run_jobs()` | `fcntl` の import が Windows の CUI 起動を妨げる。`flock` に相当するファイルロックを OS モジュールに置き、作業・出力・別出力先に対する非ブロッキング排他と異常終了後の解放を維持する。 |
| Web GUI の GPU 排他 | `WEBUI/server.py:5,229–297` の `Jobs.start()`、`reap()`、`states()`、`WEBUI/worker.py:33–34,188–193`、`PIPELINE/ndlocr_pipeline.py:125–137` の `run_logged()` | サーバーの `flock` を保持する FD をワーカーと実行中の子へ継承する。Windows ではロックの所有者とプロセス寿命を明示し、サーバー／ワーカー終了後も子が生きている間の二重起動を防ぐ。ファイルハンドルの継承だけで既存の `flock` と同じ意味になるかは仮定しない。 |
| プロセスの停止・回収 | `WEBUI/server.py:258–262` の `Jobs.start()`、`PIPELINE/ndlocr_pipeline.py:116–147,980–1014` の `run_logged()`、`run_jobs()`、`WEBUI/worker.py:114–145` の `RunControl.watch_child()` | `start_new_session`、`pass_fds`、`killpg`、`SIGINT`／`SIGKILL` が POSIX 前提。Windows のプロセスグループと Job Object を候補とし、先に停止を要求し、タイムアウト時に子孫まで回収する。Stage 3 の処理単位を保護し、OCR 子の終了後に LM Studio 待機へ進む。 |
| 日本語フォント・文字コード | `WEBUI/worker.py:148–156` の `check_font()`、`WEBUI/server.py:248–253,299–309` の `Jobs.start()`、`state()`、`PIPELINE/ndlocr_pipeline.py:125–133` の `run_logged()`、`PIPELINE/stages/stage3_v1_4.py:967–982` の `build_overlay_pdf()` | `fc-match` による確認を Windows で置き換え、PDFium の日本語描画・抽出の実測で裏付ける。リダイレクトした Python の標準出力と UTF-8 固定の読取側をそろえ、Windows 端末と Web GUI ログを確認する。 |
| パス、安全性、共有モード | `WEBUI/server.py:86–110,161–197,334–342,464–477` の `pdf_name()`、`output_directory()`、`Jobs.__init__()`、`save_upload()`、`artifact()`、`main()`、`PIPELINE/ndlocr_pipeline.py:66–85,414–426,466–486,573–603` の `atomic_json()`、`load_json()`、`select_job_output_dir()`、`prepare_ndlocr_one()`、`precheck_publish()`、`atomic_publish()`、`PIPELINE/stages/stage3_v1_4.py:33–49,1471–1480` | 予約名・文字、大小文字の衝突、ジャンクション、ユーザー ACL、長い／日本語パスを検証。GUI の状態読取や PDF ビューアと同時に置換できない場合も既存ファイルを保護し、確定済みのファイルとチェックポイントの整合性を維持する。 |
| キャッシュ互換性 | `PIPELINE/ndlocr_pipeline.py:242–292,350–374,409–439,443–494,522–569` の `ocr_cache_fingerprint()`、`bind_llm_model()`、`bind_ocr_result()`、`job_key()`、`processing_cache_dir()`、`prepare_ndlocr_one()`、`stage3_verification_issues()`。Stage 1 の `_signature()`／`classify()` は `PIPELINE/stages/stage1_v1_4.py:417–429,711–729`、Stage 2 の `candidate_signature()`／`process_candidate()` は `PIPELINE/stages/stage2_v2.py:463–518` | ソースの CRLF 変換、JSON 内の絶対パス、出力テキスト改行、画像クロップのハッシュ、PDFium ビルド情報が互換性に影響し得る。段階ごとのハッシュ検証と既存 Linux キーを維持し、再利用できる範囲を実データで確認する。 |
| 配布・テスト | `README.md:16–87,111–150`、`README.en.md`、`THIRD_PARTY_NOTICES.md:4–16`、`tests/test_cuda_env.py:13–37`、`tests/test_output_dirs.py:48–57`、`tests/test_webui.py:189–207` | Windows ランチャーとポータブル配布手順を追加する工程で、固定 wheel・VC ランタイム・モデルの再配布条件を確認する。テストは Linux の検索パス、symlink、POSIX プロセスグループに加えて Windows 固有の動作を検証する。 |

Windows の実装候補と制約の参照先。[Python subprocess](https://docs.python.org/3.12/library/subprocess.html)・[Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)・[LockFileEx](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex)・[Windows のファイル名規則](https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file)・[ONNX Runtime の CUDA DLL 読み込み](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html#preload-dlls)・[Python 組み込み用 ZIP](https://docs.python.org/3.12/using/windows.html#the-embeddable-package)

LM Studio が既定で、CUI の外部 API は明示設定を要する。Web GUI の外部モードは明示同意とモデル指定を求め、Host／Origin 検査、API キーのログ伏字、外部 API のリダイレクト制限を行う。移植後もこの通信条件を維持する。[Web GUI の設定・同意](../WEBUI/server.py#L123)・[外部 API の転送制御](../WEBUI/api_transport.py#L9)

## 5. 実行した検証

| 検証 | 結果 |
| --- | --- |
| `.venv/bin/python -m pip check` | 依存関係の不整合なし。 |
| `.venv/bin/python -m unittest discover -s tests -v` | Linux Mint 22.1、Python 3.12.3 で32件すべて成功。 |
| `bash scripts/setup_engine.sh` | 既存パッチ済みコピーと未適用コピーの両方で成功、4モデルの SHA-256 一致。 |
| GPU が見えない環境で CUI `--check` と実 PDF 処理 | どちらも終了コード1。ORT の CPU セッションへの再試行をパッチが拒否し、OCR チェックポイント・完成成果物の作成や LM Studio 接続に進まなかった。 |
| Linux 実機の CUI `--check` | RTX 5070 Ti、ドライバー 595.99.02、ORT GPU 1.26.0 で4セッションの CUDA 初期化に成功。 |
| Linux 実機の新規 OCR | 空の作業領域で共通パイプラインの OCR 処理を実行し、20ページ・376行を検証。初期検索可能 PDF と生 TXT の SHA-256 は保存済み結果と一致。OCR JSON の差分は `pdfinfo.pdf_path` のみ。実行後は GPU の計算プロセスがなく、使用メモリは実行前と同じ2 MiB。 |
| Web GUI HTTP 疎通 | ループバックで `GET /` と `GET /api/jobs` が HTTP 200。 |
| Linux で保存済みの OCR・校正の再生 | Stage 0〜3 を実行。Stage 1 の7バッチと Stage 2 の60判定をチェックポイントから再利用し、API への通信を無効化した状態で完了。 |

## 6. Linux の比較基準

基準入力は既存の `ピラミッド２_先頭20ページ.pdf`、SHA-256 は `0ba8be2e09a4f48a572a0b5c0b4339c449bae572ec32ea9dc1eca2aca5bf47a3`。元チェックポイントに記録された原本・OCR JSON・生 TXT・検索可能 PDF のハッシュを照合した。新規 GPU OCR の fingerprint も一致した。OCR は300 DPI、Stage 1 の閾値は2.0、保存済みの校正モデルは `qwen/qwen3-vl-8b`、PDFium は `5.15.2 / 159.0.8149.0`。

| 工程 | Linux の基準値と合格条件 |
| --- | --- |
| OCR／GPU | 原本、OCR JSON、初期検索可能 PDF は各20ページ。OCR 行数は376。Windows 側ではページ別の行順、文字列、座標、信頼度、初期検索可能 PDF のページ数を照合する。4セッションで CUDA EP を確認し、CUDA 初期化失敗時は非ゼロ終了、成功チェックポイントと成果物なし。OCR 子プロセスが終了し GPU 側の使用が解放された後に LM Studio へ進む。 |
| Stage 0／1 | Stage 0 は21候補・9ページ。Stage 1 は7バッチ、ルール21件、LLM 45件、統合60件・14ページ。保存応答を使用する比較では、候補 UID と順序も一致させる。 |
| Stage 2／再開 | `KEEP=31`、`REPLACE=23`、`UNREADABLE=6`、`UNRESOLVED=0`。固定応答で判定・修正文字列を照合する。実 LLM 使用時はモデル・設定と応答を記録し、再生比較と区別する。中断後は有効なバッチ／候補だけ再利用し、未判定は原 OCR を保持して `PARTIAL` として報告する。 |
| Stage 3／PDF | 保存済み結果と修正 JSON／TXT／PDF の SHA-256 がすべて一致。検索可能 PDF は20ページ、校正行23/23、全 OCR 行376/376、文字数比1.000、補足の全20ページ描画で差分率0.0。入力は既存の不可視 OCR 層を除去する経路を通った。 |
| PDF の合格条件 | 現行 Stage 3 の検証をそのまま使う。ページ数一致、文字数比0.98〜1.02、校正行・全 OCR 行のヒット率100%、背景と出力のサンプル描画差分率が各0.0005以下。既定96 DPI、支配画像判定0.90。バイト一致は同じ環境と固定結果での参照値とし、OS 間は検索・描画・テキストの検証値を比較する。 |
| 出力／回帰 | 原本 SHA-256 が変わらず、別内容の出力を上書きしないこと。Linux・WSL2・Windows の CUI／GUI で同一入力と設定を使い、完了・中断・再開・競合時・異常終了時の状態と、ログ・レポート・成果物の整合性を比較する。 |

## 7. 未確認事項と実装予定

1. **STEP 1** で OS 依存処理を専用モジュールに移す。ファイルロック、子プロセスの停止と回収、CUDA ランタイムの検索、フォントとログの扱いを先に分離する。Linux 側の起動方法、ロック寿命、キャッシュの再利用を既存テストと固定データの再生で確認する。
2. **STEP 2** で Windows x64 の固定 wheel、CUDA 12 系・cuDNN 9・VC ランタイム DLL を照合する。Windows 11 の GPU パススルー実機で `--check`、CUDA DLL 不足時の停止、GPU 解放を確認する。必要に応じてユーザーが実機を操作する。
3. **STEP 3〜4** で Windows CUI と Web GUI を通して OCR、LM Studio との実通信、Stage 0〜3、PDF 検索・描画、排他、中断・再開を確認する。画像のみの原本、縦書き／横書き、日本語・空白・長いパスを追加確認する。今回の Linux で LM Studio のローカル API から応答が得られなかったため、実 LLM 校正の再試験は残っている。
4. **STEP 5〜6** で Python・エンジン・ランタイムを同梱する BAT 起動パッケージとライセンス通知を用意し、Windows のクリーン環境と Linux・WSL2・Windows の回帰試験で確認する。Windows ネイティブと WSL2 の再検証は未実施。
5. 工程ごとにコミットし、実機結果を記録する。main への統合・公開は別途指示を受けてから行う。
