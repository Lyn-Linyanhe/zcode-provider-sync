# 探测样本

`probe_sample.mp4` 是输入能力实测用的 320×240、2 秒测试视频，画面为深色背景上的彩色圆点。

- 来源：<https://assets.testfiles.dev/video/tiny-320p.mp4>
- SHA-256：`7d7a81f56ba59c1cdaafe3d55a0cddb0334e897ce097bb5067230dbbde0eae08`
- 许可与使用说明：<https://testfiles.dev/license/>（允许用于开发、自动化测试和兼容性检查）

有些网关（例如 LongCat）不接受 base64 视频，只接受远程 URL。探测逻辑此时会改为让服务商读取同一视频的公开地址 `https://assets.testfiles.dev/video/tiny-320p.mp4`；如果当前网络或服务商无法访问该地址，视频能力会显示为“未能确认”，不会误判为不支持。

图片和音频样本不依赖文件：图片由 `capabilities.py` 现场生成 128×128 红底蓝方块 PNG，音频现场生成 0.75 秒 660Hz WAV。
