# Godfery 分支说明

这是 Godfery 自己的 ThinkSmart View 仓库，基于上游 `fubin0478/thinksmart-view`
（v1.0.2，commit 5554844）继续开发。上游更新时 pull 合并进来，自己的功能保留。

## 自己的功能

- **播客**（`device/podcast/`，端口 8098）：订阅、播放进度、音频焦点
  （语音/闹钟暂停并自动恢复、聆听时压低音量、与 QQ 音乐互斥），
  入口在 QQ 音乐页侧栏，语音工具 `self.podcast.play/control` 在
  `device/xiaozhi-client/thinksmart_client/bridge.py`。
- **云盘**（`device/drive/`，端口 8099）：只读直连 Google Drive
  （rclone remote `gdrive`，scope `drive.readonly`），PDF 阅读带目录、
  音频点击播放、笔记/EPUB 阅读，入口是主页「云盘」磁贴。
  凭据只存在设备上（`~/.config/rclone/rclone.conf`），不进仓库。
- **子页面跳转**（`device/monitor/web/home_overlay.js`）：白名单放行
  8098/8099，子页面可发 `ts:'sub', cmd:'navigate'` 跳转。

## 合并上游更新

```bash
git remote add upstream https://github.com/fubin0478/thinksmart-view.git
git fetch upstream
git merge upstream/main   # 或上游新版本 tag，如 v1.0.3
# 有冲突时优先保留播客/云盘相关改动，解决后 git add + git commit
git push origin main
```

## 部署到设备

设备 OTA 已指向本仓库 `glider110/thinksmart-view`
（`device/system/bin/thinksmart_ota.py` 的 DEFAULT_CONFIG），
播客/云盘目录也在 OTA 清单里，升级不会再覆盖掉。
发布新版本：打 `vX.Y.Z` 形式的 tag 并发 GitHub Release
（OTA 只认纯三段版本号，当前首个自有版本是 v1.0.3，
基于上游 v1.0.2；合并上游新版后版本号继续往上加）。
手动部署单个服务：把 `device/podcast/`、`device/drive/` 同步到设备
`~/thinksmart-view/device/`，systemd unit 在
`device/configs/systemd-system/`，装到 `/etc/systemd/system/` 后
`systemctl daemon-reload && systemctl enable --now thinksmart-podcast thinksmart-drive`。
