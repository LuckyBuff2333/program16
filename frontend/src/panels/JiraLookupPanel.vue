<template>
  <div class="test-panel">
    <div class="section-title">Jira 查询</div>
    <el-tabs v-model="activeTab" type="card">

      <!-- ==================== Jira查询（原有功能） ==================== -->
      <el-tab-pane label="Jira查询" name="jira">
        <el-alert type="info" :closable="false"
          title="通过 Jira 号或 JQL 语句查询 Bug 概要及根因，支持批量输入（逗号/空格/换行分隔）。"></el-alert>

        <el-card shadow="never" style="margin-top:12px">
          <div class="input-row" style="display:flex;gap:10px;align-items:flex-start">
            <el-input v-model="query" type="textarea" :rows="3"
              placeholder="输入 Jira 号（如 VCU-12345）或 JQL（如 summary ~ &quot;全屏手写页面与dock栏有缝隙&quot;）"
              @keydown.ctrl.enter="doLookup" @keydown.meta.enter="doLookup"></el-input>
            <div style="display:flex;flex-direction:column;gap:8px">
              <el-button type="primary" :loading="loading" @click="doLookup">查询</el-button>
              <el-button @click="query=''">清空</el-button>
            </div>
          </div>
          <div class="preset-bar" style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            <el-button size="small" type="danger" :loading="todayBugLoading" @click="queryTodayNewBugs">今日新增 Bug</el-button>
            <el-button size="small" type="warning" :loading="yesterdayBugLoading" @click="queryYesterdayNewBugs">昨日新增 Bug</el-button>
            <el-button size="small" type="success" :loading="weekBugLoading" @click="queryWeekNewBugs">本周新增 Bug</el-button>
            <el-button size="small" type="info" :loading="lastWeekBugLoading" @click="queryLastWeekNewBugs">上周新增 Bug</el-button>
            <el-button size="small" type="primary" @click="fillSummaryQuery">描述查 Jira 号</el-button>
            <el-divider direction="vertical" style="margin:0 4px"></el-divider>
            <el-date-picker v-model="customDateRange" type="daterange" value-format="YYYY-MM-DD"
              range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期"
              size="small" style="width:260px" />
            <el-button size="small" type="success" :loading="customDateBugLoading" @click="queryCustomDateBugs">时间段查询</el-button>
            <el-divider direction="vertical" style="margin:0 4px"></el-divider>
            <el-checkbox v-model="filterAiPreliminary" size="small">过滤AI初步分析结果</el-checkbox>
            <el-checkbox v-model="filterCloudCache" size="small" @change="onFilterCloudCacheChange">云端已有缓存</el-checkbox>
          </div>
        </el-card>

        <el-card v-if="rows.length || errors.length" shadow="never" style="margin-top:14px">
          <div style="display:flex;align-items:center;gap:12px;margin-bottom:10px;flex-wrap:wrap">
            <span class="section-title" style="margin:0">查询结果</span>
            <div class="stat-bar" style="display:flex;gap:6px;align-items:center">
              <el-tag type="info" size="small">总数 <b>{{ rows.length }}</b></el-tag>
              <el-tag type="warning" size="small">待执行 <b>{{ pendingCount }}</b></el-tag>
              <el-tag type="success" size="small">已分析 <b>{{ analyzedCount }}</b></el-tag>
              <el-tag v-if="cacheLoaded" type="info" size="small">有缓存 <b>{{ cloudCacheCount }}</b></el-tag>
              <span v-if="cacheLoading" class="cache-spinner" title="正在检查云端缓存"></span>
              <el-tag v-if="errors.length" type="danger" size="small">失败 {{ errors.length }}</el-tag>
            </div>
            <el-tag type="info" size="small">{{ mode === 'jql' ? 'JQL 模式' : 'Key 模式' }}</el-tag>
            <div style="margin-left:auto;display:flex;gap:8px;align-items:center">
              <el-button size="small" link type="primary" @click="copyAllKeys">复制所有 Key</el-button>
            </div>
          </div>

          <el-table :data="displayedRows" size="small" stripe border max-height="520"
            :default-sort="{ prop: 'key', order: 'ascending' }">
            <el-table-column prop="key" label="Jira 号" width="150" sortable>
              <template #default="{ row }">
                <span style="font-weight:600;color:#409eff">{{ row.key }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="summary" label="概要" min-width="320" show-overflow-tooltip>
              <template #default="{ row }"><span>{{ row.summary }}</span></template>
            </el-table-column>
            <el-table-column prop="status" label="状态" width="110" sortable>
              <template #default="{ row }">
                <el-tag size="small" :type="statusType(row.status)">{{ row.status }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="created" label="创建日期" width="120" sortable></el-table-column>
            <el-table-column prop="has_cloud_cache" label="云端缓存" width="90" align="center" sortable>
              <template #default="{ row }">
                <el-tag v-if="cacheLoaded" :type="row.has_cloud_cache ? 'success' : 'info'" size="small">{{ row.has_cloud_cache ? '有' : '无' }}</el-tag>
                <span v-else style="color:#c0c4cc">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="has_ai_preliminary" label="AI初步" width="80" align="center" sortable>
              <template #default="{ row }">
                <el-tag :type="row.has_ai_preliminary ? 'success' : 'info'" size="small">{{ row.has_ai_preliminary ? '有' : '无' }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="root_cause" label="根本原因" min-width="320" show-overflow-tooltip>
              <template #default="{ row }">
                <span :style="{ color: row.root_cause && row.root_cause !== '（未填写）' ? '#67c23a' : '#c0c4cc' }">
                  {{ row.root_cause }}
                </span>
              </template>
            </el-table-column>
          </el-table>

          <template v-if="errors.length">
            <div style="margin-top:14px;font-weight:600;color:#f56c6c;font-size:13px">查询失败</div>
            <el-table :data="errors" size="small" stripe border style="margin-top:6px">
              <el-table-column prop="key" label="Jira 号" width="180"></el-table-column>
              <el-table-column prop="error" label="错误信息" min-width="400"></el-table-column>
            </el-table>
          </template>
        </el-card>

        <el-empty v-else-if="!loading && queried" description="未查询到任何结果，请检查输入" style="margin-top:20px"></el-empty>
        <el-empty v-else-if="!loading" description="输入 Jira 号或 JQL，按 Ctrl+Enter 查询" style="margin-top:20px"></el-empty>
      </el-tab-pane>

      <!-- ==================== 表格查询（新增） ==================== -->
      <el-tab-pane label="表格查询" name="table">
        <el-alert type="info" :closable="false"
          title="从 VCS BUG 多维表格按创建日期查询记录，支持快捷时间范围和AI初步分析结果过滤。"></el-alert>

        <el-card shadow="never" style="margin-top:12px">
          <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
            <el-button type="danger" size="small" :loading="tbl.loading" @click="tblQueryToday">今日</el-button>
            <el-button type="warning" size="small" :loading="tbl.loading" @click="tblQueryYesterday">昨日</el-button>
            <el-button type="success" size="small" :loading="tbl.loading" @click="tblQueryThisWeek">本周</el-button>
            <el-button type="info" size="small" :loading="tbl.loading" @click="tblQueryLastWeek">上周</el-button>
            <el-divider direction="vertical" style="margin:0 4px"></el-divider>
            <span style="font-size:13px;color:#606266">自定义范围</span>
            <el-date-picker v-model="tbl.dateRange" type="daterange" size="small"
              range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期"
              value-format="YYYY-MM-DD" style="width:260px"
              @change="onDateRangeChange"></el-date-picker>
            <el-button type="primary" size="small" :loading="tbl.loading" @click="tblQueryCustom">查询</el-button>
            <el-divider direction="vertical" style="margin:0 4px"></el-divider>
            <el-checkbox v-model="tbl.filterAi" size="small">过滤AI初步分析结果</el-checkbox>
            <el-select v-model="tbl.filterTime" size="small" clearable placeholder="问题发生时间" style="width:160px" @change="onFilterTimeChange">
              <el-option label="有问题发生时间" value="has" />
              <el-option label="无问题发生时间" value="no" />
            </el-select>
          </div>
        </el-card>

        <el-card v-if="tbl.rows.length" shadow="never" style="margin-top:14px">
          <div style="display:flex;align-items:center;gap:12px;margin-bottom:10px;flex-wrap:wrap">
            <span class="section-title" style="margin:0">查询结果</span>
            <div class="stat-bar" style="display:flex;gap:6px;align-items:center">
              <el-tag type="info" size="small">总数 <b>{{ tbl.rows.length }}</b></el-tag>
              <el-tag type="warning" size="small">待分析 <b>{{ tblPendingCount }}</b></el-tag>
              <el-tag type="success" size="small">已分析 <b>{{ tblAnalyzedCount }}</b></el-tag>
              <el-tag v-if="tbl.filterTime === 'has'" type="success" size="small">有时间 <b>{{ tblTimeCount }}</b></el-tag>
              <el-tag v-else-if="tbl.filterTime === 'no'" type="danger" size="small">无时间 <b>{{ tblNoTimeCount }}</b></el-tag>
            </div>
            <el-tag v-if="tbl.dateLabel" type="info" size="small">{{ tbl.dateLabel }}</el-tag>
            <div style="margin-left:auto;display:flex;gap:8px;align-items:center">
              <el-button size="small" link type="primary" @click="tblCopyAllKeys">复制所有 Jira 号</el-button>
            </div>
          </div>

          <el-table :data="tblDisplayedRows" size="small" stripe border max-height="520"
            :default-sort="{ prop: '创建日期', order: 'descending' }">
            <el-table-column type="index" label="#" width="50" align="center"></el-table-column>
            <el-table-column prop="jira号" label="Jira号" width="180" sortable>
              <template #default="{ row }">
                <span style="font-weight:600;color:#409eff">{{ row['jira号'] }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="创建日期" label="创建日期" width="180" sortable></el-table-column>
            <el-table-column prop="问题发生时间" label="问题发生时间" width="180" sortable>
              <template #default="{ row }">
                <span :style="{ color: row['问题发生时间'] ? '#67c23a' : '#c0c4cc' }">
                  {{ row['问题发生时间'] || '-' }}
                </span>
              </template>
            </el-table-column>
            <el-table-column prop="AI初步分析结果" label="AI初步分析结果" min-width="300" show-overflow-tooltip>
              <template #default="{ row }">
                <span :style="{ color: row['AI初步分析结果'] && row['AI初步分析结果'] !== '-' ? '#67c23a' : '#c0c4cc' }">
                  {{ row['AI初步分析结果'] || '-' }}
                </span>
              </template>
            </el-table-column>
          </el-table>
        </el-card>

        <el-empty v-else-if="!tbl.loading && tbl.queried" description="未查询到任何记录" style="margin-top:20px"></el-empty>
        <el-empty v-else-if="!tbl.loading" description="点击快捷按钮或选择日期范围后查询" style="margin-top:20px"></el-empty>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script lang="ts">
// @ts-nocheck
import { ElMessage } from 'element-plus';
import { api } from '../composables/utils';

export default {
  name: 'JiraLookupPanel',
  data() {
    return {
      activeTab: 'jira',
      // ─── Jira查询（原有） ───
      query: '',
      loading: false,
      lastLookupAt: {} as Record<string, number>,
      queried: false,
      todayBugLoading: false,
      yesterdayBugLoading: false,
      weekBugLoading: false,
      lastWeekBugLoading: false,
      customDateRange: [] as string[],
      customDateBugLoading: false,
      filterAiPreliminary: true,
      filterCloudCache: false,
      cacheLoading: false,
      cacheLoaded: false,
      cacheAbortCtrl: null as AbortController | null,
      cacheReqSeq: 0,
      cloudCacheMap: {} as Record<string, { has: boolean; ts: number }>,
      rows: [] as any[],
      errors: [] as any[],
      mode: 'keys',
      // ─── 表格查询（新增） ───
      tbl: {
        loading: false,
        queried: false,
        dateRange: null as [string, string] | null,
        filterAi: true,
        filterTime: '' as '' | 'has' | 'no',
        rows: [] as any[],
        dateLabel: '',
      },
    };
  },
  computed: {
    // Jira查询 computed
    displayedRows() {
      let r = this.rows;
      if (this.filterAiPreliminary) r = r.filter((x: any) => !x.has_ai_preliminary);
      // 云端缓存只看“待执行”部分：已分析的不再进入缓存筛选
      if (this.filterCloudCache && this.cacheLoaded) r = r.filter((x: any) => !x.has_ai_preliminary && x.has_cloud_cache);
      return r;
    },
    analyzedCount() {
      return this.rows.filter((r: any) => r.has_ai_preliminary).length;
    },
    pendingCount() {
      return this.rows.length - this.analyzedCount;
    },
    cloudCacheCount() {
      // 只有勾选并真正加载完缓存后才有意义
      if (!this.filterCloudCache || !this.cacheLoaded) return 0;
      return this.rows.filter((r: any) =>
        r.has_cloud_cache && !r.has_ai_preliminary).length;
    },
    // 表格查询 computed
    tblDisplayedRows() {
      let rows = this.tbl.rows;
      if (this.tbl.filterAi) {
        rows = rows.filter((r: any) => !r['AI初步分析结果'] || r['AI初步分析结果'] === '-');
      }
      if (this.tbl.filterTime === 'has') {
        rows = rows.filter((r: any) => r['问题发生时间'] && r['问题发生时间'].trim());
      } else if (this.tbl.filterTime === 'no') {
        rows = rows.filter((r: any) => !r['问题发生时间'] || !r['问题发生时间'].trim());
      }
      return rows;
    },
    tblAnalyzedCount() {
      return this.tbl.rows.filter((r: any) => r['AI初步分析结果'] && r['AI初步分析结果'] !== '-' && r['AI初步分析结果'] !== '').length;
    },
    tblPendingCount() {
      return this.tbl.rows.length - this.tblAnalyzedCount;
    },
    tblTimeCount() {
      let rows = this.tbl.rows;
      if (this.tbl.filterAi) {
        rows = rows.filter((r: any) => !r['AI初步分析结果'] || r['AI初步分析结果'] === '-');
      }
      return rows.filter((r: any) => r['问题发生时间'] && r['问题发生时间'].trim()).length;
    },
    tblNoTimeCount() {
      let rows = this.tbl.rows;
      if (this.tbl.filterAi) {
        rows = rows.filter((r: any) => !r['AI初步分析结果'] || r['AI初步分析结果'] === '-');
      }
      return rows.filter((r: any) => !r['问题发生时间'] || !r['问题发生时间'].trim()).length;
    },
  },
  methods: {
    onFilterTimeChange() { /* 筛选通过 computed 自动生效，无需额外操作 */ },
    // ─── Jira查询 methods（原有逻辑不变） ───
    statusType(s: string) {
      const st = (s || '').toLowerCase();
      if (st.includes('closed') || st.includes('完成') || st.includes('已关闭')) return 'success';
      if (st.includes('progress') || st.includes('进行')) return '';
      if (st.includes('reopen') || st.includes('重开')) return 'warning';
      if (st.includes('todo') || st.includes('待')) return 'info';
      return 'info';
    },
    fillSummaryQuery() {
      this.query = 'summary ~ "全屏手写页面与dock栏有缝隙" AND project = VCS_Info4.0_High_Platform_PATAC_Jira';
      setTimeout(() => {
        const el = document.querySelector('textarea');
        if (el) {
          el.focus();
          const len = this.query.length;
          (el as HTMLTextAreaElement).setSelectionRange(len, len);
        }
      }, 30);
    },
    checkLookupCooldown(key: string) {
      const now = Date.now();
      const last = this.lastLookupAt[key] || 0;
      if (now - last < 30000) {
        const left = Math.ceil((30000 - (now - last)) / 1000);
        ElMessage.warning(`操作太频繁，请 ${left} 秒后再试`);
        return false;
      }
      this.lastLookupAt[key] = now;
      return true;
    },
    async doLookup() {
      const q = this.query.trim();
      if (!q) return ElMessage.warning('请输入 Jira 号或 JQL');
      if (!this.checkLookupCooldown('lookup')) return;
      this.abortCloudCache();
      this.loading = true; this.queried = true; this.rows = []; this.errors = [];
      try {
        const result = await api('/api/test/jira_lookup', { method: 'POST', body: JSON.stringify({ query: q }) });
        const data = result.data || {};
        this.rows = data.rows || [];
        this.errors = data.errors || [];
        this.mode = data.mode || 'keys';
        if (!this.rows.length && !this.errors.length) ElMessage.info('未查询到结果');
        else if (this.errors.length) ElMessage.warning(`成功 ${this.rows.length} 条，失败 ${this.errors.length} 条`);
        else ElMessage.success(`成功查询 ${this.rows.length} 条`);
      } catch (e: any) {
        ElMessage.error('查询失败: ' + e.message);
      } finally {
        this.loading = false;
        if (this.filterCloudCache) await this.enrichWithCloudCache();
      }
    },
    async queryTodayNewBugs() {
      if (!this.checkLookupCooldown('today')) return;
      const jql = 'created >= startOfDay() AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira';
      this.query = jql;
      this.todayBugLoading = true;
      this.abortCloudCache();
      this.loading = true; this.queried = true; this.rows = []; this.errors = [];
      try {
        const result = await api('/api/test/jira_lookup', { method: 'POST', body: JSON.stringify({ query: jql }) });
        const data = result.data || {};
        this.rows = data.rows || [];
        this.errors = data.errors || [];
        this.mode = data.mode || 'jql';
        if (!this.rows.length) ElMessage.info('今日暂无新增 Bug');
        else ElMessage.success(`今日新增 ${this.rows.length} 个 Bug`);
      } catch (e: any) {
        ElMessage.error('查询失败: ' + e.message);
      } finally {
        this.loading = false;
        this.todayBugLoading = false;
        if (this.filterCloudCache) await this.enrichWithCloudCache();
      }
    },
    async queryYesterdayNewBugs() {
      if (!this.checkLookupCooldown('yesterday')) return;
      const jql = 'created >= startOfDay("-1d") AND created <= endOfDay("-1d") AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira';
      this.query = jql;
      this.yesterdayBugLoading = true;
      this.abortCloudCache();
      this.loading = true; this.queried = true; this.rows = []; this.errors = [];
      try {
        const result = await api('/api/test/jira_lookup', { method: 'POST', body: JSON.stringify({ query: jql }) });
        const data = result.data || {};
        this.rows = data.rows || [];
        this.errors = data.errors || [];
        this.mode = data.mode || 'jql';
        if (!this.rows.length) ElMessage.info('昨日暂无新增 Bug');
        else ElMessage.success(`昨日新增 ${this.rows.length} 个 Bug`);
      } catch (e: any) {
        ElMessage.error('查询失败: ' + e.message);
      } finally {
        this.loading = false;
        this.yesterdayBugLoading = false;
        if (this.filterCloudCache) await this.enrichWithCloudCache();
      }
    },
    weekStartDate() {
      const now = new Date();
      const day = now.getDay();
      const diff = (day + 6) % 7;
      const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - diff);
      const mm = String(monday.getMonth() + 1).padStart(2, '0');
      const dd = String(monday.getDate()).padStart(2, '0');
      return `${monday.getFullYear()}-${mm}-${dd}`;
    },
    async queryWeekNewBugs() {
      if (!this.checkLookupCooldown('week')) return;
      const jql = `created >= "${this.weekStartDate()}" AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira`;
      this.query = jql;
      this.weekBugLoading = true;
      this.abortCloudCache();
      this.loading = true; this.queried = true; this.rows = []; this.errors = [];
      try {
        const result = await api('/api/test/jira_lookup', { method: 'POST', body: JSON.stringify({ query: jql }) });
        const data = result.data || {};
        this.rows = data.rows || [];
        this.errors = data.errors || [];
        this.mode = data.mode || 'jql';
        if (!this.rows.length) ElMessage.info('本周暂无新增 Bug');
        else ElMessage.success(`本周新增 ${this.rows.length} 个 Bug`);
      } catch (e: any) {
        ElMessage.error('查询失败: ' + e.message);
      } finally {
        this.loading = false;
        this.weekBugLoading = false;
        if (this.filterCloudCache) await this.enrichWithCloudCache();
      }
    },
    async queryLastWeekNewBugs() {
      if (!this.checkLookupCooldown('lastWeek')) return;
      const jql = 'created >= startOfWeek(-1) AND created < startOfWeek() AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira';
      this.query = jql;
      this.lastWeekBugLoading = true;
      this.abortCloudCache();
      this.loading = true; this.queried = true; this.rows = []; this.errors = [];
      try {
        const result = await api('/api/test/jira_lookup', { method: 'POST', body: JSON.stringify({ query: jql }) });
        const data = result.data || {};
        this.rows = data.rows || [];
        this.errors = data.errors || [];
        this.mode = data.mode || 'jql';
        if (!this.rows.length) ElMessage.info('上周暂无新增 Bug');
        else ElMessage.success(`上周新增 ${this.rows.length} 个 Bug`);
      } catch (e: any) {
        ElMessage.error('查询失败: ' + e.message);
      } finally {
        this.loading = false;
        this.lastWeekBugLoading = false;
        if (this.filterCloudCache) await this.enrichWithCloudCache();
      }
    },
    async queryCustomDateBugs() {
      if (!this.customDateRange || this.customDateRange.length !== 2) {
        ElMessage.warning('请先选择开始和结束日期'); return;
      }
      if (!this.checkLookupCooldown('customDate')) return;
      const [start, end] = this.customDateRange;
      const toSlash = (s: string) => s.replace(/-/g, '/');
      // 结束日期取次日 00:00 作为开区间，保证结束当天全天包含
      const dt = new Date(end);
      dt.setDate(dt.getDate() + 1);
      const p2 = (n: number) => String(n).padStart(2, '0');
      const endExclusive = `${dt.getFullYear()}/${p2(dt.getMonth() + 1)}/${p2(dt.getDate())}`;
      const jql = `created >= "${toSlash(start)}" AND created < "${endExclusive}" AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira`;
      this.query = jql;
      this.customDateBugLoading = true;
      this.abortCloudCache();
      this.loading = true; this.queried = true; this.rows = []; this.errors = [];
      try {
        const result = await api('/api/test/jira_lookup', { method: 'POST', body: JSON.stringify({ query: jql }) });
        const data = result.data || {};
        this.rows = data.rows || [];
        this.errors = data.errors || [];
        this.mode = data.mode || 'jql';
        const label = `${start} ~ ${end}`;
        if (!this.rows.length) ElMessage.info(`${label} 无新增 Bug`);
        else ElMessage.success(`${label} 新增 ${this.rows.length} 个 Bug`);
      } catch (e: any) {
        ElMessage.error('查询失败: ' + e.message);
      } finally {
        this.loading = false;
        this.customDateBugLoading = false;
        if (this.filterCloudCache) await this.enrichWithCloudCache();
      }
    },
    abortCloudCache() {
      this.cacheReqSeq += 1;
      if (this.cacheAbortCtrl) {
        try { this.cacheAbortCtrl.abort(); } catch { /* ignore */ }
      }
      this.cacheAbortCtrl = null;
      this.cacheLoading = false;
      this.cacheLoaded = false;
    },
    onFilterCloudCacheChange(checked: boolean) {
      if (checked && this.rows.length) {
        this.enrichWithCloudCache();
      } else if (!checked) {
        this.abortCloudCache();
      }
    },
    async enrichWithCloudCache() {
      if (!this.rows.length || !this.filterCloudCache) return;
      this.abortCloudCache();
      const seq = this.cacheReqSeq;
      const ctrl = new AbortController();
      this.cacheAbortCtrl = ctrl;
      const ttl = 10 * 60 * 1000;
      const now = Date.now();
      const keys = this.rows.map((r: any) => r.key);
      const cachedMap: Record<string, boolean> = {};
      const missing: string[] = [];
      for (const key of keys) {
        const entry = this.cloudCacheMap[key];
        if (entry && now - entry.ts < ttl) cachedMap[key] = entry.has;
        else missing.push(key);
      }
      // 10 分钟内全部命中本地缓存，不再请求云端
      if (!missing.length) {
        this.rows = this.rows.map((r: any) => ({ ...r, has_cloud_cache: cachedMap[r.key] === true }));
        this.cacheLoaded = true;
        this.cacheLoading = false;
        this.cacheAbortCtrl = null;
        return;
      }
      this.cacheLoading = true;
      try {
        const result = await api('/api/trigger_time/batch_read', {
          method: 'POST',
          body: JSON.stringify({ bugids: missing, cache_only: true, include_error_mapping: false }),
          signal: ctrl.signal,
        });
        if (ctrl.signal.aborted || seq !== this.cacheReqSeq) return;
        const timeMap: Record<string, boolean> = {};
        (result.data?.rows || []).forEach((r: any) => {
          timeMap[r.bugid] = !!r.current_time;
        });
        const stamp = Date.now();
        for (const key of missing) {
          const has = timeMap[key] === true;
          cachedMap[key] = has;
          this.cloudCacheMap[key] = { has, ts: stamp };
        }
        this.rows = this.rows.map((r: any) => ({ ...r, has_cloud_cache: cachedMap[r.key] === true }));
        this.cacheLoaded = true;
      } catch (e) {
        // 缓存检查失败/被新查询打断不阻塞主流程
      } finally {
        if (seq === this.cacheReqSeq) {
          this.cacheLoading = false;
          this.cacheAbortCtrl = null;
        }
      }
    },
    copyAllKeys() {
      const list = this.displayedRows;
      if (!list.length) return ElMessage.warning('暂无结果');
      const text = list.map((r: any) => r.key).join(', ');
      navigator.clipboard.writeText(text).then(() => ElMessage.success(`已复制 ${list.length} 个 Key`));
    },

    // ─── 表格查询 methods（新增） ───
    fmtDate(d: Date): string {
      const y = d.getFullYear();
      const m = String(d.getMonth() + 1).padStart(2, '0');
      const dd = String(d.getDate()).padStart(2, '0');
      return `${y}-${m}-${dd}`;
    },
    weekMonday(): Date {
      const now = new Date();
      const day = now.getDay();
      const diff = (day + 6) % 7;
      return new Date(now.getFullYear(), now.getMonth(), now.getDate() - diff);
    },
    async tblDoQuery(dateFrom: string, dateTo: string, label: string) {
      if (!this.checkLookupCooldown('tbl_' + label)) return;
      this.tbl.loading = true;
      this.tbl.queried = true;
      this.tbl.rows = [];
      this.tbl.dateLabel = label;
      try {
        const result = await api('/api/test/bitable_vcs_query', {
          method: 'POST',
          body: JSON.stringify({ date_from: dateFrom, date_to: dateTo, filter_ai: false }),
        });
        const data = result.data || {};
        this.tbl.rows = data.rows || [];
        if (!this.tbl.rows.length) ElMessage.info(`${label}：无记录`);
        else ElMessage.success(`${label}：${this.tbl.rows.length} 条记录`);
      } catch (e: any) {
        ElMessage.error('表格查询失败: ' + e.message);
      } finally {
        this.tbl.loading = false;
      }
    },
    tblQueryToday() {
      const today = this.fmtDate(new Date());
      this.tbl.dateRange = [today, today];
      this.tblDoQuery(today, today, '今日');
    },
    tblQueryYesterday() {
      const y = new Date();
      y.setDate(y.getDate() - 1);
      const yd = this.fmtDate(y);
      this.tbl.dateRange = [yd, yd];
      this.tblDoQuery(yd, yd, '昨日');
    },
    tblQueryThisWeek() {
      const monday = this.weekMonday();
      const now = new Date();
      const from = this.fmtDate(monday);
      const to = this.fmtDate(now);
      this.tbl.dateRange = [from, to];
      this.tblDoQuery(from, to, '本周');
    },
    tblQueryLastWeek() {
      const thisMonday = this.weekMonday();
      const lastMonday = new Date(thisMonday);
      lastMonday.setDate(lastMonday.getDate() - 7);
      const lastSunday = new Date(lastMonday);
      lastSunday.setDate(lastSunday.getDate() + 6);
      const from = this.fmtDate(lastMonday);
      const to = this.fmtDate(lastSunday);
      this.tbl.dateRange = [from, to];
      this.tblDoQuery(from, to, '上周');
    },
    tblQueryCustom() {
      if (!this.tbl.dateRange || !this.tbl.dateRange[0] || !this.tbl.dateRange[1]) {
        return ElMessage.warning('请选择日期范围');
      }
      this.tblDoQuery(this.tbl.dateRange[0], this.tbl.dateRange[1], `${this.tbl.dateRange[0]} ~ ${this.tbl.dateRange[1]}`);
    },
    onDateRangeChange() {
      // 选择范围后自动查询
      if (this.tbl.dateRange && this.tbl.dateRange[0] && this.tbl.dateRange[1]) {
        this.tblQueryCustom();
      }
    },
    tblCopyAllKeys() {
      const list = this.tblDisplayedRows;
      if (!list.length) return ElMessage.warning('暂无结果');
      const text = list.map((r: any) => r['jira号']).join(', ');
      navigator.clipboard.writeText(text).then(() => ElMessage.success(`已复制 ${list.length} 个 Jira 号`));
    },
  },
};
</script>

<style scoped>
.cache-spinner {
  display: inline-block;
  width: 12px;
  height: 12px;
  border: 2px solid #dcdfe6;
  border-top-color: #409eff;
  border-radius: 50%;
  animation: cache-spin 0.8s linear infinite;
}
@keyframes cache-spin {
  to { transform: rotate(360deg); }
}
</style>
