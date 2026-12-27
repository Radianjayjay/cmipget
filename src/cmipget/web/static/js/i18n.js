const english = (document.documentElement.dataset.language || sessionStorage.getItem("lang")) === "en";
const tr = (zh, en) => (english ? en : zh);
const words = {
  文件: "Files", 状态: "Status", 主机: "Host", "已接收 MB": "Received MB", "复用 MB": "Reused MB",
  错误: "Error", 重试时间: "Retry", 镜像: "Mirrors", 分段: "Segments", 健康状态: "Health",
  进度比例: "Progress", 审计: "Audit", 事件: "Events", 已记录文件: "Files", 活跃连接: "Streams",
  分片范围: "Ranges", 时间: "Time", 说明: "Details", "检查 NetCDF": "Check NetCDF", 模式: "Model",
  成员: "Member", 网格: "Grid", 日历: "Calendar", 检查结果: "Findings", 运行中: "Running",
  已暂停: "Paused", 已完成任务: "Completed jobs", 总下载速率: "Combined rate", 任务: "Job",
  完成文件: "Files", 进度: "Progress", 优先级: "Priority", 操作: "Actions", 继续: "Resume",
  暂停: "Pause", 取消: "Cancel", 重试: "Retry", 暂无记录: "No records",
  "手动检查目录中的科学数据。": "Run a scientific check on this directory.",
  "请先选择任务。": "Select a job first.",
};
const translate = (v) => (english && Object.hasOwn(words, v) ? words[v] : v);
