# 第三者のライセンス・帰属表示 / Third-party notices

## NDLOCR-Lite

- **著作者 / Author**: 国立国会図書館 / National Diet Library, Japan
- **上流 / Upstream**: [ndl-lab/ndlocr-lite](https://github.com/ndl-lab/ndlocr-lite)
- **固定コミット / Pinned commit**: [`ba8bb854d7b3f8e904bebc47e710a9ce64ade939`](https://github.com/ndl-lab/ndlocr-lite/tree/ba8bb854d7b3f8e904bebc47e710a9ce64ade939)
- **ライセンス / License**: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · [固定コミットのライセンス原文 / License text at the pinned commit](https://github.com/ndl-lab/ndlocr-lite/blob/ba8bb854d7b3f8e904bebc47e710a9ce64ade939/LICENCE)
- **変更 / Changes**: [同梱パッチ](patches/ndlocr-lite-v2-cuda.patch)は行認識を1ワーカーに制限し、CUDAセッションを確認するCLIオプションを追加します。The bundled patch serializes line recognition and adds CLI options to check CUDA sessions and stop on a whole-session fallback. [PDFium v5対応パッチ / PDFium v5 patch](patches/ndlocr-lite-v2-pdfium5.patch) はPDFページのレンダリングをv5のAPIに変更します。The additional patch migrates PDF page rendering to the v5 API.
- **関連ライセンス / Dependency notices**: [上流の依存関係ライセンス一覧 / Upstream dependency notices](https://github.com/ndl-lab/ndlocr-lite/blob/ba8bb854d7b3f8e904bebc47e710a9ce64ade939/LICENCE_DEPENDENCEIES)

## レイアウト認識モデル / Layout recognition model

セットアップ時に上流から取得するレイアウト認識モデルは、DINOv3を蒸留したViT-Tinyを利用しています。上流の案内に従って [DINOv3ライセンス](https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md) の条件も適用されます。モデル重みはこの配布リポジトリには収録していません。

The upstream layout model fetched during setup uses a ViT-Tiny backbone distilled from DINOv3. The [DINOv3 License](https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md) also applies as specified by upstream. The model weights are fetched separately during setup.

インストールされる依存ライブラリ、利用者が選ぶAIモデルや文書には、それぞれの条件が適用されます。 / Installed dependencies, user-selected AI models, and input documents remain subject to their respective terms.

## Windows ポータブル版 / Windows portable build

ポータブル ZIP は固定された OCR モデルと上流のライセンスを `.engine/ndlocr-lite/` に収録します。DINOv3 ライセンス原文は `licenses/DINOv3-LICENSE.md` に含まれます。 / The portable ZIP includes the pinned OCR models and upstream notices under `.engine/ndlocr-lite/` and the DINOv3 License under `licenses/`.

- CPython 3.12.10 x64 のライセンスは `python/LICENSE.txt`。 / The CPython license is included as `python/LICENSE.txt`.
- ランタイムと Python ライブラリのライセンスは `python/Lib/site-packages/` の各 `.dist-info` などに同梱。CUDA と cuDNN は NVIDIA の条件が適用されます。 / Library notices are included with their distributions. NVIDIA terms apply to the CUDA and cuDNN binaries. [CUDA Toolkit EULA](https://docs.nvidia.com/cuda/archive/12.9.2/eula/index.html) · [cuDNN SLA](https://docs.nvidia.com/cudnn/reference/eula/)
- x64 のアプリローカル VC++ DLL には Microsoft の再配布条件が適用されます。 / App-local x64 Visual C++ DLLs are subject to Microsoft's redistribution terms. [Microsoft terms and REDIST list](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files)
- Noto Sans CJK JP Regular 2.004 は SIL Open Font License 1.1。原文は `licenses/NotoSansCJK-OFL.txt`。 / Noto Sans CJK JP Regular 2.004 is licensed under SIL OFL 1.1, included in `licenses/`. [Noto CJK](https://github.com/notofonts/noto-cjk/releases/tag/Sans2.004)
- FlatBuffers 25.12.19 の Apache License 2.0 原文は `licenses/FlatBuffers-LICENSE` に収録。 / The Apache License 2.0 for FlatBuffers 25.12.19 is included under `licenses/`. [FlatBuffers license](https://github.com/google/flatbuffers/blob/v25.12.19/LICENSE)
- OpenCV 4.14.0.94 の Windows wheel に含まれる FFmpeg プラグインは LGPL 2.1 系です。配布時は同じ GitHub Release に `OpenCV-FFmpeg-source.zip` を添付します。 / The OpenCV Windows wheel includes a replaceable FFmpeg video plugin under the LGPL 2.1 family of terms. Its corresponding sources and build scripts accompany the binary release as `OpenCV-FFmpeg-source.zip`. [Upstream corresponding source](https://github.com/opencv/opencv_3rdparty/tree/33d5aa904ed04725cedd042394227520e49db453)
