# Windows ネイティブ対応 STEP 1 完了報告

2026年12月7日、専用クローンの `feature/windows-native` で OS 依存処理を分離した。実装コミットは `73ecd3c`。基準は [STEP 0 の調査結果](windows-native-step0.md)。検証環境は Linux Mint 22.1、Python 3.12.3、RTX 5070 Ti、NVIDIA ドライバー 595.99.02、ONNX Runtime GPU 1.26.0、pypdfium2 5.15.2。

## 1. CUDA ランタイム管理

[platform_runtime.py](../PIPELINE/platform_runtime.py#L22) に `cuda_env()` を移した。既存の `LD_LIBRARY_PATH`、NVIDIA wheel の `nvidia/*/lib`、システムの CUDA ディレクトリの順序と重複除去を維持した。CUI と Web GUI のプリフライト、実 OCR は同じ処理を使う。既存の CUDA 探索テストは分離後の関数に対して従来の判定を実行する。

## 2. ファイルロック

[platform_runtime.py](../PIPELINE/platform_runtime.py#L41) の `try_file_lock()` が非ブロッキングの排他を提供し、パイプラインは従来どおり作業領域と出力先に `.ndlocr.lock` を使う。GUI サーバーは `gpu.lock` を取得し、ワーカーとその子プロセスへロックを保持する FD を渡す。サーバー側が FD を閉じても、ワーカー側の異常終了後に子プロセスが生きていればロックは残る。最後の FD が閉じられると解放される。ジョブ履歴の復旧判定も同じロックを使う。

## 3. プロセス管理

[platform_runtime.py](../PIPELINE/platform_runtime.py#L66) にワーカーとログ付きの子プロセスの起動、プロセスグループへの中断シグナル、5秒後の強制終了、終了待ちを移した。CUI は既存の端末プロセスグループを使い、GUI のワーカーとステージ子プロセスは個別のセッションで起動する。OCR 子の完了待ちと成果物検証の後に LM Studio 待機へ進む。Stage 3 の安全な保存境界は [RunControl.watch_child()](../WEBUI/worker.py#L110) が維持する。

## 4. フォント・ファイル操作・文字コード

`fc-match` での日本語フォント確認、Web GUI の `umask`、ログ末尾のバイト単位読取、状態 JSON のアトミックな保存を OS モジュールに集約した。子プロセスの引数はリストのまま渡し、ログ読取は従来の UTF-8 と置換デコードを使う。状態保存は同じディレクトリの一時ファイルに書き込み、`fsync` と置換で確定する。パス検証、成果物のハッシュ照合、上書き拒否、Stage 3 の生成・公開条件は既存処理を維持した。

| 変更ファイル | 内容 |
| --- | --- |
| [PIPELINE/platform_runtime.py](../PIPELINE/platform_runtime.py) | Linux／WSL2 の CUDA、ファイルロック、子プロセス、フォント、ファイル・ログ入出力。 |
| [PIPELINE/ndlocr_pipeline.py](../PIPELINE/ndlocr_pipeline.py) | 共通インターフェースを使ってロックを取得し、プリフライトと子プロセスを実行し、チェックポイントを保存。 |
| [WEBUI/server.py](../WEBUI/server.py) | GPU ロックの取得と引き渡し、ジョブ起動・終了回収、ログ読取、作成ファイルの権限設定を共通化。 |
| [WEBUI/worker.py](../WEBUI/worker.py) | 引き継いだロックとプロセスグループ管理を共通化し、フォント確認を委譲。 |
| [tests/test_cuda_env.py](../tests/test_cuda_env.py)・[tests/test_webui.py](../tests/test_webui.py) | CUDA テストとワーカー起動のモックを分離後の呼び出し先に更新。 |
| [tests/test_platform_runtime.py](../tests/test_platform_runtime.py) | ロック競合、親 FD 閉鎖・ワーカー異常終了後のロック寿命、強制終了と回収、Unicode の引数と UTF-8 ログ、アトミック保存の失敗時保護、フォント判定の6件を追加。 |

## 5. テストと STEP 0 比較

| 検証 | 結果 |
| --- | --- |
| ユニットテスト | 既存32件と追加6件のすべて成功。`.venv/bin/python -m unittest discover -s tests -v`。依存整合性チェックと既存 Bash スクリプトの構文チェックも成功。 |
| Linux の CUDA 初期化 | RTX 5070 Ti で `PIPELINE/run_ndlocr_pipeline.sh --check` が成功。検出器と3種類の認識器の CUDA セッションを確認。GPU が見えない環境では終了コード1で停止。 |
| Linux の新規初期 OCR | 空の作業領域から実行し、原本、OCR JSON、初期検索可能 PDF は各20ページ、OCR 行は376。原本、OCR JSON、生 TXT、初期検索可能 PDF の SHA-256 と OCR fingerprint は STEP 0 の新規実行と一致。OCR 終了後、GPU の計算プロセスはなく、使用メモリは2 MiB。 |
| 保存応答での Stage 0〜3 | STEP 0 の同じ PDF で Stage 0 は21候補・9ページ。Stage 1 は7バッチを再利用し、統合候補60件。Stage 2 は60判定を再利用し、KEEP 31、REPLACE 23、UNREADABLE 6、UNRESOLVED 0。 |
| 検索性・外観 | Stage 3 の厳密検証は `OK`。校正行23/23、全行376/376、文字数比1.000。96 DPI で全20ページの描画差分率が0.0。補正 JSON・TXT・PDF は STEP 0 と SHA-256 が一致。 |
| Web GUI | 実サーバーと実ワーカーを起動。日本語ファイル名でアップロードし、LM Studio 待機中の並行ジョブを HTTP 409 で拒否。同じ設定で中断、再実行、再開、完了、成果物ダウンロードを検証。待機中の API 呼び出しはなく、再開後はローカルのテスト用サーバーへモデル一覧を問い合わせた2件のみ。 |
| キャッシュ互換性 | 元の設定とキャッシュのコピーを使った CUI 再生で、OCR・Stage 1・Stage 2 の保存済みキーと全キャッシュファイルの SHA-256、最終ジョブキーが一致。再実行では LM 確認を省略し、検証済み Stage 3 を再利用した。GUI 試験では別ポートのテスト用サーバーを使い、接続先変更に応じたキーで保存済みバッチ・候補応答を再利用した。 |

今回の校正検証には保存済み応答を使用し、新規の LLM 推論は実行していない。CUI 再生の LM 待機関数には固定モデル名を返すテスト用の代替処理を使った。Linux の新規 GPU OCR と Web GUI のワーカー起動・状態遷移は実処理で検証した。ローカルの実 LM Studio への接続はこの工程の判定に不要だった。

## 6. 残存する OS 依存箇所

- Windows 用 DLL の検索と読み込み、固定 Windows wheel・VC ランタイムの確認、BAT 起動と配布は後続工程。既存の Bash ランチャーとエンジン取得スクリプトは Linux／WSL2 の経路として残る。
- Windows 向けファイルロックと子プロセスへの保持、異常終了時のプロセスツリー回収、日本語フォントの検出、Windows 側のファイル権限は未実装。
- Windows コンソールが出力する文字コード、CRLF、長いパス・予約名・ジャンクション、同時読取時のアトミックな置換、日本語 PDF の描画・文字抽出を実機で確認する必要がある。
- Linux の実機回帰は完了。WSL2 での再実行、Windows ネイティブの CUI／GUI と GPU 実機、実 LM Studio との連携再試験は未実施。

検証ログは専用クローンの `OUTPUT/step1/` に保存した。main への統合、リモートへの push、リリース公開は行っていない。
