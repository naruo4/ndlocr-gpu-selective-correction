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
