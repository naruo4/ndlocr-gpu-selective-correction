# STEP 6 最終回帰と Windows 配布準備

## Linux／Windows の比較基準

[STEP 0](windows-native-step0.md) の20ページ PDF、300 DPI、固定4モデル、保存済み Stage 1 の7バッチと Stage 2 の60件を使用する。実 LM Studio を使った Windows の一気通貫検証結果は [STEP 5](windows-native-step5.md#step-5-windows-実機結果) に記録した。応答の揺らぎを排除する再現実験では LM Studio を使用しない。

比較は、空の出力先で実行した新規 CUDA OCR と、同一の Linux OCR を入力にした応答再生の二つを行う。OCR はページ数、行数、順序、文字列、座標、信頼度を照合する。OCR JSON の `pdfinfo.pdf_path` を除き、初期 OCR TXT は改行コードを統一した上で、任意の末尾改行1つだけを同一視する。初期 OCR PDF は SHA-256 が一致すれば同一と判定し、PDFium のページ別抽出文字列の一致状況も記録する。SHA-256 が異なる初期 PDF はページ別抽出文字列の一致を必要とする。再生では Stage 0・1 の候補 UID と順序、Stage 2 の判定と修正文、補正 JSON／TXT、PDF のページ別抽出文字列、全20ページの描画差分を比較する。検索性と描画の基準は STEP 0 のまま適用する。

Linux Mint 22.1、RTX 5070 Ti、ドライバー 595.99.02 で4モデルの CUDA 初期化と終了後の GPU 解放を確認した。新規 OCR は20ページ・376行で、STEP 0 の新規 OCR の JSON／TXT／PDF と SHA-256 が一致した。保存済み応答で校正行23/23、全行376/376の検索、全20ページの描画差分率0.0を確認した。Linux Bash CUI と GUI の保存キャッシュ試験では補正 JSON／TXT／PDF の SHA-256 が STEP 0 と一致した。GUI は排他の HTTP 409、中断、再実行、サーバー再起動後の復旧、成果物の取得を確認した。

## Windows 実機による比較結果

- Windows の新規 GPU OCR は20ページ・376行。正規化した初期 OCR JSON、初期 OCR PDF のバイト列、Stage 0〜3、補正済みの成果物、校正行23/23と全行376/376の検索性、全20ページの描画が Linux 基準と一致した。
- 初期 OCR TXT は Linux で LF 396個、Windows で CRLF 395個。改行コードを統一すると、Linux に末尾改行が1つある点だけが異なる。本文、行順、途中の空行は一致した。
- 初期 OCR PDF の SHA-256 は両方とも `769dca5d49f0dcd23daf33ff33d10754c8d40811df60ea13c7b5246a974265a7`。同じ Linux PDFium で両 PDF を抽出すると全20ページの文字列が一致した。一方、Windows 実機報告の抽出ハッシュは Linux と異なった。Wine の同梱 Windows PDFium でも同一 PDF の抽出結果が Linux と異なることを再現した。Windows 実機での抽出文字列自体は回収していない。
- 確認済みの末尾改行と抽出環境の扱いを比較スクリプトに反映し、提出結果を再判定した。最終結果は `differences: []` だった。

## Windows での新規 OCR と保存応答の再生

検証機に配布候補 ZIP、ローカルで作成した検証素材 ZIP、STEP 0 と同じ `ピラミッド２_先頭20ページ.pdf` をコピーする。検証素材 ZIP には OCR 由来データと保存応答が含まれるため、配布用 ZIP や GitHub への添付には使わない。元 PDF は付属しないので、手元の同一 PDF を指定する。

```powershell
$Local = Join-Path $env:USERPROFILE ('NDLOCR 比較 ' + (Get-Date -Format yyyyMMdd-HHmmss))
$Downloads = Join-Path $env:USERPROFILE 'Downloads'
Expand-Archive -LiteralPath (Join-Path $Downloads 'NDLOCR-Windows-x64.zip') -DestinationPath $Local
Expand-Archive -LiteralPath (Join-Path $Downloads 'STEP6-Windows-comparison.zip') -DestinationPath $Local
$App = Join-Path $Local 'NDLOCR-Windows-x64'
$Fixture = Join-Path $Local 'windows-replay'
$Py = Join-Path $App 'python\python.exe'
$Pdf = Join-Path $Downloads 'ピラミッド２_先頭20ページ.pdf'
$Native = Join-Path $Local 'ネイティブ OCR'
$Out = Join-Path $Local 'OS 比較結果'

& $Py -I -X utf8 -u (Join-Path $App 'PIPELINE\ocr_cuda.py') --pdf $Pdf --output-dir $Native
if ($LASTEXITCODE -ne 0) { throw 'Fresh CUDA OCR failed' }

& $Py -I -X utf8 -u (Join-Path $Fixture 'verify_windows_regression.py') --app-root $App --fixture $Fixture --pdf $Pdf --native-ocr $Native --reference (Join-Path $Fixture 'reference.json') --out $Out
Get-Content -Raw -Encoding utf8 (Join-Path $Out 'comparison.json')
```

`differences` が空なら、OCR、再生結果、検索性、描画が比較基準を満たしている。`ocr_txt_with_terminal_newline_equal` は改行コード変換後の末尾改行を含む TXT の一致、`ocr_pdf_extracted_text_equal` は初期 PDF のページ別抽出文字列の一致を示す。`ocr_pdf_bytes_equal` と `corrected_pdf_bytes_equal` は各 PDF のバイト一致を示す。差分があれば `comparison.json` と実行ログを保存する。途中で停止した場合は PowerShell の出力と停止した工程を記録する。実 LM Studio を使う GUI の確認は [STEP 5 の手順](windows-native-step5.md#windows-実機での検証) を使う。

## WSL2 の最終確認

ユーザーによる WSL2 実環境での CUI・GUI の最終検証は、いずれも正常に完了した。以下は再確認時の手順。

Windows がホストで WSL2 を起動できる環境から実施する。既存の Ubuntu 端末で `nvidia-smi` を確認し、`feature/windows-native` の検証コミットを専用チェックアウトに用意する。[Linux／WSL2 のセットアップ](../README.md#セットアップ) に従って既存の手順で Python 環境とエンジンを準備する。

```bash
.venv/bin/python -m unittest discover -s tests -v
bash PIPELINE/run_ndlocr_pipeline.sh --check
.venv/bin/python WEBUI/server.py --port 7863
```

Windows のブラウザーで `http://127.0.0.1:7863/` を開き、GPU 確認を実行する。短い PDF を新規処理し、LM Studio への引き継ぎ、検索可能 PDF の取得、中断と再実行を確認する。LM Studio の接続先は [WSL2 の設定](../README.md#4-lm-studioの設定) を使用する。CUI の全工程も確認する場合は別の作業・出力フォルダーを指定する。

```bash
bash PIPELINE/run_ndlocr_pipeline.sh "$HOME/検証.pdf" --work-dir OUTPUT/step6-wsl/work --output-dir OUTPUT/step6-wsl/result
```

## 統合前の最終回帰

GUI の設定欄に、設定がジョブ開始時に確定する旨の案内を追加した。Linux で案内が設定欄に表示されること、保存済み応答による既存ジョブの排他、中断、再実行、サーバー再起動後の継続、成果物の取得を確認した。補正 JSON・TXT・PDF は STEP 0 と SHA-256 が一致し、校正行23/23、全行376/376の検索と全20ページの描画差分ゼロを再確認した。ユニットテストは89件中82件成功し、Windows 専用7件をスキップした。

## GitHub Releases の配布手順

配布用の ZIP は [STEP 5 のビルダー](windows-native-step5.md#ビルド担当者向け) で、Microsoft の再配布条件を満たす x64 CRT を指定して作成する。今回の候補は Microsoft 公式ランタイム x64 14.52.37029 を使う。CRT DLL、Python、CUDA／cuDNN、4モデル、PDFium、フォント、上流の帰属と関連ライセンスを照合する。著作物・保存応答を含むテスト素材や作業データは配布対象に含めない。公開担当者は Microsoft、NVIDIA、および同梱モデルの再配布条件を確認する。[Microsoft の再配布条件](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files) · [第三者のライセンス](../THIRD_PARTY_NOTICES.md)

正式リリースの承認後、GitHub Releases に `NDLOCR-Windows-x64.zip`、`OpenCV-FFmpeg-source.zip`、`SHA256SUMS.txt` を添付する。公開前に認証済みの下書きで往復確認する場合も、配布権限を持つ担当者の承認後に実施する。GitHub の制限は1ファイル **2 GiB 未満**。Release Assets API が返す `size`、`digest` を手元の記録と照合し、実際に取得した ZIP のサイズと SHA-256 も別途照合する。[GitHub のサイズ上限](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases) · [Release Assets API](https://docs.github.com/en/rest/releases/assets)

```bash
repo=naruo4/ndlocr-gpu-selective-correction
tag='承認済みタグ'
gh api "repos/$repo/releases/tags/$tag" --jq '.assets[] | [.name, .size, .digest] | @tsv'
mkdir -p downloaded-release
gh release download "$tag" --repo "$repo" --pattern NDLOCR-Windows-x64.zip --pattern OpenCV-FFmpeg-source.zip --pattern SHA256SUMS.txt --dir downloaded-release
(cd downloaded-release && sha256sum -c SHA256SUMS.txt)
```

OpenCV wheel の `opencv_videoio_ffmpeg4140_64.dll` は、OpenCV 4.14.0 が固定する上流 DLL と SHA-256 が一致した。対応ソース ZIP は下記コミットのアーカイブで、FFmpeg、依存ソース、OpenCV 側ラッパーおよびビルドスクリプトを含む。[OpenCV の DLL 固定情報](https://github.com/opencv/opencv/blob/4.14.0/3rdparty/ffmpeg/ffmpeg.cmake) · [対応ソース](https://github.com/opencv/opencv_3rdparty/tree/33d5aa904ed04725cedd042394227520e49db453)

ローカル候補で ZIP のサイズとハッシュを検証する。GitHub 上の実ダウンロード照合はリリース素材のアップロード後に実施する。
