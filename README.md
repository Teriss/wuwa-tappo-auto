# wuwa-tappo-auto

Wuwa Tappo 自动领取宝箱工具。

## 功能
- 定时检测并自动领取宝箱
- 后台静默点击，不抢鼠标、不抢焦点
- 支持半透明模式（最低 25% 透明度）
- 支持组队模式，仅识别并领取自己的宝箱
- 支持读取冷却倒计时，自动调整下次检测时间
- 支持多显示器与高 DPI 缩放，拖动桌宠位置自动跟随

## 使用方式
双击 `start.bat` 即可开始运行（默认每 60 秒检测一次，按 `Ctrl+C` 停止）。

常用命令：
```powershell
# 仅检测不点击
python auto_claim.py --once --dry-run

# 立即执行一次
python auto_claim.py --once

# 持续运行（自定义检测间隔，单位秒）
python auto_claim.py --interval 60
```

## 文件说明
- `auto_claim.py`：主程序
- `templates/`：识别模板
- `start.bat`：启动脚本
- `start_admin.bat`：管理员权限启动脚本（备用）
