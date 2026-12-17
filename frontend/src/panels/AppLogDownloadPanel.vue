<template>
  <div class="test-panel">
    <div class="section-title">App.log 下载</div>
    <el-alert type="info" :closable="false"
      title="从内网服务器拉取 app.log 并保存到本地 logs/ 目录，完成后可直接打开目录查看。" />
    <el-alert type="warning" :closable="false" style="margin-top:8px"
      title="默认拉取当天日志；选择日期范围后按日期升序拼接多天内容，缺失日期（服务未运行或已被保留期清理）会自动跳过。" />

    <el-card shadow="never" style="margin-top:14px">
      <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap">
        <el-radio-group v-model="source" size="default">
          <el-radio-button label="pc">PC (10.22.126.133)</el-radio-button>
          <el-radio-button label="online">线上 (10.203.67.142)</el-radio-button>
        </el-radio-group>
        <el-date-picker v-model="dateRange" type="daterange" value-format="YYYY-MM-DD"
          range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期"
          :shortcuts="dateShortcuts" :disabled="downloading" style="width:250px" />
        <el-button type="primary" :loading="downloading" @click="downloadLog" :disabled="downloading">
          <span v-if="!downloading" style="margin-right:4px">⬇</span>
          {{ downloading ? '拉取中...' : `拉取 ${source === 'pc' ? 'PC' : '线上'} app.log` }}
        </el-button>
        <el-button type="success" plain @click="openFolder">
          📂 打开目录
        </el-button>
        <span v-if="statusMsg" :style="{ color: statusOk ? '#67c23a' : '#f56c6c', fontSize: '13px' }">{{ statusMsg }}</span>
      </div>
      <div v-if="savedPath" style="margin-top:12px;padding:10px 14px;background:#f5f7fa;border-radius:6px;font-size:12px;color:#606266;display:flex;align-items:center;gap:8px">
        <span style="color:#909399">保存位置：</span>
        <code style="color:#303133;word-break:break-all">{{ savedPath }}</code>
      </div>
      <div v-if="fileList.length" style="margin-top:8px;padding:10px 14px;background:#f5f7fa;border-radius:6px;font-size:12px;color:#606266">
        <span style="color:#909399">实际包含文件（{{ fileList.length }} 个）：</span>
        <span style="word-break:break-all">{{ fileList.join('、') }}</span>
      </div>
    </el-card>

    <el-card shadow="never" style="margin-top:14px" v-if="downloadHistory.length">
      <div style="font-weight:600;margin-bottom:10px;font-size:13px">拉取历史</div>
      <el-table :data="downloadHistory" size="small" stripe border max-height="260">
        <el-table-column type="index" label="#" width="50" />
        <el-table-column prop="time" label="时间" width="180" />
        <el-table-column prop="range" label="日期范围" width="180" />
        <el-table-column prop="status" label="状态" width="100" align="center">
          <template #default="{row}">
            <el-tag :type="row.status === '成功' ? 'success' : 'danger'" size="small">{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="message" label="备注" min-width="200" show-overflow-tooltip />
      </el-table>
    </el-card>
  </div>
</template>

<script lang="ts">
// @ts-nocheck
import { ElMessage } from 'element-plus';

// 日期格式化（YYYY-MM-DD）
function fmtDate(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

// 往前偏移 n 天的日期对象
function daysAgo(n: number): Date {
  const d = new Date();
  d.setDate(d.getDate() - n);
  return d;
}

export default {
  name: 'AppLogDownloadPanel',
  data() {
    return {
      source: 'pc',
      // 默认拉取当天（与改造前行为一致），可改为任意日期区间
      dateRange: [fmtDate(new Date()), fmtDate(new Date())],
      dateShortcuts: [
        { text: '今天', value: () => [new Date(), new Date()] },
        { text: '近 3 天', value: () => [daysAgo(2), new Date()] },
        { text: '近 7 天', value: () => [daysAgo(6), new Date()] },
        { text: '近 30 天', value: () => [daysAgo(29), new Date()] },
      ],
      downloading: false,
      statusMsg: '',
      statusOk: false,
      savedPath: '',
      fileList: [] as string[],
      downloadHistory: [] as Array<{ time: string; status: string; range: string; message: string }>,
    };
  },
  methods: {
    async downloadLog() {
      const [start, end] = (this.dateRange || []) as string[];
      // 前置校验：开始日期不能晚于今天（下游会直接返回 400，这里先拦一道）
      if (start && start > fmtDate(new Date())) {
        ElMessage.warning('开始日期不能晚于今天');
        return;
      }
      this.downloading = true;
      this.statusMsg = '';
      this.savedPath = '';
      this.fileList = [];
      const now = new Date().toLocaleString('zh-CN');
      const rangeText = `${start || '今天'} ~ ${end || '今天'}`;
      // 请求参数：日期范围为空时不下发，让下游按默认（当天）处理
      const params = new URLSearchParams({ source: this.source });
      if (start && end) {
        params.set('start_date', start);
        params.set('end_date', end);
      }
      // 客户端超时按天数放大：单日 5 分钟，跨天每天追加 2 分钟
      const days = start && end
        ? Math.max(1, Math.round((new Date(end).getTime() - new Date(start).getTime()) / 86400000) + 1)
        : 1;
      const timeoutMs = Math.max(300000, days * 120000);
      try {
        const resp = await fetch(`/api/applog/download?${params.toString()}`, {
          signal: AbortSignal.timeout(timeoutMs),
        });
        const body = await resp.json();
        if (!body.ok) throw new Error(body.message || '拉取失败');
        const data = body.data;
        this.savedPath = data.path;
        this.fileList = Array.isArray(data.files) ? data.files : [];
        this.statusMsg = `拉取成功（${data.size_mb} MB${this.fileList.length ? '，' + this.fileList.length + ' 个文件' : ''}）`;
        this.statusOk = true;
        this.downloadHistory.unshift({ time: now, status: '成功', range: rangeText, message: `${data.size_mb} MB → ${data.path}` });
        ElMessage.success('app.log 已保存到 logs/ 目录');
      } catch (e: any) {
        const msg = e?.message || '拉取失败';
        this.statusMsg = msg;
        this.statusOk = false;
        this.downloadHistory.unshift({ time: now, status: '失败', range: rangeText, message: msg });
        ElMessage.error('拉取失败: ' + msg);
      } finally {
        this.downloading = false;
      }
    },
    async openFolder() {
      try {
        const resp = await fetch('/api/applog/open_folder', { method: 'POST' });
        const body = await resp.json();
        if (!body.ok) throw new Error(body.message);
        ElMessage.success('已打开 logs 目录');
      } catch (e: any) {
        ElMessage.error('打开目录失败: ' + (e?.message || e));
      }
    },
  },
};
</script>
