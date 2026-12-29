# 贡献与第三方资料

VitaCouncil 3.2 是多人协作的课程项目。感谢最初实现核心引擎与调度、健康与营养能力、行动规划及工作台的项目成员，以及后续产品整合和测试参与者。公开快照由 [ALPHA-SISYPHE](https://github.com/ALPHA-SISYPHE) 整理。首次公开提交的作者标识仅说明谁发布快照，不代表所有代码由其独立创作。

未为项目整体指定开源许可证。原有权利、源文件中的署名和第三方条款分别保留。请勿在提交或反馈中上传私人报告、个人数据、访问凭据和模型账单。

## 运行组件

- Python 依赖及版本约束见 [requirements.txt](../requirements.txt)，涵盖 LangGraph、FastAPI、Pydantic、OpenAI SDK、RapidOCR、ONNX Runtime 等。后端环境需自行安装，仓库不分发虚拟环境或模型权重。
- 前端依赖和版本见 [package.json](../frontend/package.json) 及 [package-lock.json](../frontend/package-lock.json)。随网页构建提供[前端依赖许可及声明](FRONTEND-LICENSES.txt)，包含可能未打入最终页面的传递依赖。安装包未附许可正文时可按其中的包名与版本查上游声明。
- Accio Work 是用户体验设计的参考。VitaCouncil 为独立课程项目，未声明与参考产品存在隶属或合作关系。

## 专业资料与局限

- [营养和价格来源](../data/nutrition/sources.json)列出 USDA SR28、价格参考、能量公式与适用范围。价格仅作估算。原始网页快照不在公开包内。
- [健康资料索引](../data/medical/sources.json)保留对应来源、定位及适用边界，供核对项目内规则依据。
- [活动参考](../data/activity_references.json)注明 Herrmann 等的 [2024 Adult Compendium of Physical Activities](https://pacompendium.com/adult-compendium/) 与单位换算来源。群体参考值不代表个人实测。

项目内评测案例和示例用于开发与回归，不能用来推断临床有效性。
