# LanguageChatBot

Telegram 语言交流社区机器人。

## 当前功能
- 用户注册
- 管理员审核
- 多语言选择
- 用户举报
- SQLite 数据库存储

## 部署
使用 Render 免费 Web Service。
支持 HTTPS Webhook。

## 管理员命令
/users 查看成员
/approve 批准成员
/reject 暂停成员
/reports 查看举报

## 用户命令
/start 开始
/language 选择语言
/report 提交举报
/help 查看帮助

## 注意
机器人密钥和管理员 ID 保存在 Render 环境变量中。
免费服务器可能休眠，数据库可能在重启后丢失。
匿名随机匹配功能待开发。
