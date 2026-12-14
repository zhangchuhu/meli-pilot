# 服饰图片生成/优化参考指南

仅在用户要求基于原图或检索候选生成、编辑、优化商品图时读取并执行。检索本身不需要生成图片。

## 先锁定原商品设计

查看用户原图，记录可见的颜色、轮廓、长度、领型、袖型、面料纹理、印花、口袋、缝线、纽扣、拉链、镂空、拼接、饰边和配件。鞋包帽饰对应检查鞋底、鞋面、提手、肩带、帽檐、扣具、饰件等结构。

原图是设计依据。候选可能只是相似款，不能把候选的口袋、扣具、拼接或其它设计混入原商品。被遮挡或不可见的背面与结构不可凭空补全；优先选择保留原可见面的构图，需要展示未知部分时请用户提供参考。

## 可以调整的展示元素

在用户要求范围内调整背景、布光、留白、画幅、摆放方式、模特姿势和画面清晰度；保持商品关键部位可见。调整姿势或角度若迫使模型猜测未知结构，应缩小调整幅度。不要用“时尚化”“升级款式”等宽泛提示引入设计变化。

默认保持商品颜色、花纹布局、面料观感、尺寸比例和所有结构。不能以优化为由收腰、改裙长、改领口、增加口袋、移除缝线、改变扣具数量、替换图案或消除商品本身的标识。柔和补光不能使颜色失真；增强清晰度不能编造面料纹理。

## 提示词模板

将原图作为商品参考，候选作为构图/光线参考，并明确两者角色。按真实可见特征替换方括号内容：

```text
Use the original product image as the source of truth for the product.
keep the exact garment from the original product image
change only presentation, not the product design
do not add or remove pockets, seams, closures, trims, or panels unless they already exist in the original
Preserve the original color, silhouette, proportions, fabric texture, print placement, neckline, sleeves, hem, and all visible construction details.
Product details to preserve: [observed features from the original image].
Use the candidate image only as a reference for [requested lighting/background/composition]. Do not transfer its product design.
Presentation changes requested: [specific changes requested by the user].
Keep the originally visible product surfaces visible; do not invent unseen construction.
Do not add watermarks, promotional text, or new logos.
```

非服装类时保留三句强制约束，并补充鞋、包或饰品实际结构约束。原图无法取得且工具不能引用对话图片时，不以相似候选替代原图生成“原款”，应请用户补充可用原图。

## 生成后的核验与交付

将生成图与原图逐项对照，优先检查容易漂移的口袋数量、纽扣位置、拼接线、花纹布局、领口、袖口、下摆和商品比例。设计变化或不确定时明确指出，不宣称精准保款；若可修正，针对具体差异编辑，同一失败修正最多尝试 2 次。

将生成图标为“生成/编辑后的展示图”，附上实际输出附件或路径。它不是从商品网站找到的原图，不可回填 `clean_image_url`，也不能提高检索结果的 `same_image` 或 confidence。只有实际取自商品页并通过访问与视觉检查的图片资源才可用于该字段。
