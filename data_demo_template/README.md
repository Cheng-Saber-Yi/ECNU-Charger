# 模拟设备模板目录 (`data_demo_template/`)

本目录仅包含 **100% 虚构的演示设备身份与占位编码（`99990000000001`–`99990000000013`）**：

- `device_identity_demo.example.json`：13 台虚构设备及 2 条虚构禁用历史错误码示例。
- `socket_identity_demo.example.json`：130 个虚构插口（`front_view_right_to_left`）。

运行 `python tools/init_demo_db.py` 或 `START_DEMO.bat` 时，程序仅会读取虚构数据并写入独立的 `data/demo_ecnu_charger.db`（严禁写入 `data/ecnu_charger.db` 或 `data/mock_history.db`）。

> 若要在本地私有部署中监测真实设备，请自行在已加入 `.gitignore` 的 `data/registry/` 中创建对应身份文件，**切勿提交真实二维码或完整设备编码至 GitHub**。
