<template>
  <div class="wf-page">
    <el-tabs v-model="flowTab" class="wf-tabs">
      <el-tab-pane label="流程添加" name="add">
    <el-card shadow="never" class="wf-shell">
      <div class="wf-head">
        <div>
          <div class="wf-title">流程工厂</div>
          <div class="wf-subtitle">把已有功能串成流程，上一步的结果可以传给下一步，并控制每步是否展示输出。</div>
        </div>
        <div class="wf-head-actions">
          <el-input v-model="workflow.name" size="small" placeholder="流程名称" style="width:190px"></el-input>
          <el-button size="small" @click="newWorkflow">新建</el-button>
          <el-button size="small" type="primary" @click="saveWorkflow">保存</el-button>
          <el-select v-model="savedId" size="small" placeholder="载入已保存流程" style="width:180px" @change="loadSaved">
            <el-option v-for="s in savedList" :key="s.id" :label="s.name" :value="s.id"></el-option>
          </el-select>
          <el-button size="small" type="danger" plain circle :disabled="!savedId" title="删除当前流程" @click="deleteSavedWorkflow">×</el-button>
        </div>
      </div>

      <div class="wf-toolbar">
        <el-cascader v-model="actionPick" :options="actionTree" :props="{ emitPath: false, expandTrigger: 'hover' }"
          filterable clearable size="small" placeholder="选择功能（页面 → 子页面 → 功能）" style="width:360px"></el-cascader>
        <el-button size="small" type="primary" @click="addStep">＋ 添加步骤</el-button>
        <div class="wf-toolbar-right">
          <el-checkbox v-model="continueOnError" size="small">失败后继续</el-checkbox>
          <el-button type="success" :loading="running" :disabled="!workflow.steps.length" @click="runWorkflow">▶ 运行流程</el-button>
          <el-button v-if="running" type="danger" @click="stopWorkflow">停止</el-button>
        </div>
      </div>

      <el-alert v-if="!workflow.steps.length" type="info" :closable="false" show-icon
        title="还没有步骤：先从上方选择一个已有功能，点击“添加步骤”，再按顺序连接输入来源。" style="margin-top:12px"></el-alert>

      <div class="wf-workspace">
      <div class="wf-canvas">
        <template v-for="(step, index) in workflow.steps" :key="step.id">
          <div class="wf-step-wrap">
            <el-card shadow="never" class="wf-step-card" :class="{ 'is-running': step.status === 'running', 'is-error': step.status === 'error', 'is-open': expandedResultId === step.id }">
              <div class="wf-step-head">
                <div class="wf-step-main">
                  <div class="wf-step-index">{{ index + 1 }}</div>
                  <div class="wf-step-copy">
                    <div class="wf-step-name">{{ step.name || actionMeta(step.action).label }}</div>
                    <div class="wf-step-desc">{{ stepSummary(step) }}</div>
                  </div>
                </div>
                <div class="wf-step-actions">
                  <el-tag v-if="step.status === 'running'" type="warning" size="small" effect="light">运行中</el-tag>
                  <el-tag v-else-if="step.status === 'done'" type="success" size="small" effect="light">完成</el-tag>
                  <el-tag v-else-if="step.status === 'error'" type="danger" size="small" effect="light">失败</el-tag>
                  <el-tag v-else-if="step.status === 'skipped'" type="info" size="small" effect="light">已跳过</el-tag>
                  <el-button v-if="step.showOutput && results[step.id]" size="small" type="primary" plain @click.stop="toggleResult(step)">
                    {{ expandedResultId === step.id ? '收起' : '展示' }}
                  </el-button>
                  <el-button size="small" text @click.stop="openStepEditor(step)">编辑</el-button>
                </div>
              </div>

            </el-card>
            <div v-if="expandedResultId === step.id" class="wf-result-section">
              <div class="wf-result-header">
                <div>
                  <strong>输出结果</strong>
                  <el-tag size="small" type="info">步骤 {{ index + 1 }} · {{ step.name }}</el-tag>
                  <span v-if="results[step.id]" class="wf-hint">{{ results[step.id].message }}</span>
                </div>
                <el-button size="small" text @click="expandedResultId = ''">收起结果</el-button>
              </div>
              <template v-if="results[step.id]">
                <div class="wf-output-params">
                  <span class="wf-hint">可复用输出：</span>
                  <div v-for="o in actionOutputs(step.action)" :key="o.key" class="wf-output-param">
                    <el-tag size="small" type="info">{{ o.label }}</el-tag>
                    <span class="wf-output-preview">{{ outputPreview(step, o.key) }}</span>
                    <el-button link type="primary" size="small" @click="copyOutput(step, o.key)">复制</el-button>
                  </div>
                </div>
                <TimeExtractPanel v-if="step.action === 'time_modify_read'"
                  :key="'wf-time-modify-' + step.id + '-' + stepResultKeys(step)"
                  initial-tab="timeEdit" :prefill-input="stepResultKeys(step)" :auto-load="false"
                  :initial-time-rows="results[step.id].rows || []"
                  :read-error-mapping="!!step.config.include_error_mapping" />
                <JiraLookupPanel v-else-if="jiraQueryAction(step.action)"
                  :key="'wf-jira-' + step.id + '-' + stepResultQuery(step)"
                  :initial-query="stepResultQuery(step)" :initial-rows="results[step.id].rows || []"
                  :initial-errors="(results[step.id].meta && results[step.id].meta.errors) || []"
                  :initial-mode="results[step.id].meta && results[step.id].meta.mode || ''"
                  :initial-filter-ai-preliminary="false" :auto-lookup="false" />
                <template v-else>
                  <div class="wf-result-filters">
                    <el-input v-model="resultFilter.keyword" size="small" clearable placeholder="搜索结果内容" style="width:220px"></el-input>
                    <el-select v-model="resultFilter.field" size="small" clearable placeholder="筛选字段" style="width:150px" @change="resultFilter.value = ''">
                      <el-option label="全部字段" value=""></el-option>
                      <el-option v-for="col in outputColumns(step)" :key="col" :label="col" :value="col"></el-option>
                    </el-select>
                    <el-input v-if="resultFilter.field" v-model="resultFilter.value" size="small" clearable placeholder="包含内容" style="width:180px"></el-input>
                    <el-tag size="small" type="info">{{ filteredResultRows(step).length }} / {{ results[step.id].rows ? results[step.id].rows.length : 0 }} 条</el-tag>
                  </div>
                  <el-table v-if="filteredResultRows(step).length" :data="filteredResultRows(step).slice(0, 100)" size="small" stripe border max-height="520">
                    <el-table-column v-for="col in outputColumns(step)" :key="col" :prop="col" :label="col" min-width="140" show-overflow-tooltip>
                      <template #default="{ row }">{{ formatCell(row[col]) }}</template>
                    </el-table-column>
                  </el-table>
                  <el-empty v-else description="当前筛选条件下没有结果" :image-size="60"></el-empty>
                </template>
              </template>
              <el-empty v-else description="运行流程后在此查看该步骤结果" :image-size="70"></el-empty>
            </div>
          </div>
          <div v-if="index < workflow.steps.length - 1" class="wf-connector">
            <div class="wf-connector-line"></div>
            <span>↓ 继续下一功能</span>
            <div class="wf-connector-line"></div>
          </div>
        </template>
      </div>
      </div>

      <el-dialog v-model="editorVisible" :title="'编辑步骤 ' + (editorIndex + 1)" width="760px" destroy-on-close>
        <template v-if="editingStep">
          <div class="wf-editor-row">
            <span class="wf-label">步骤名称</span>
            <el-input v-model="editingStep.name" size="small" style="width:320px"></el-input>
            <el-checkbox v-model="editingStep.showOutput" size="small" @change="onShowOutputChange(editingStep)">允许展示输出</el-checkbox>
          </div>
          <div class="wf-editor-row">
            <span class="wf-label">功能</span>
            <el-cascader v-model="editingStep.action" :options="actionTree" :props="{ emitPath: false, expandTrigger: 'hover' }"
              filterable clearable size="small" style="width:360px" @change="onActionChange(editingStep)"></el-cascader>
          </div>
          <div v-if="actionMeta(editingStep.action).sourceable" class="wf-editor-row">
            <span class="wf-label">输入来源</span>
            <el-select v-model="editingStep.source" size="small" style="width:360px">
              <el-option label="手动输入 / 本步骤配置" value="manual"></el-option>
              <el-option v-for="o in sourceOutputOptions(editorIndex)" :key="o.value" :label="o.label" :value="o.value"></el-option>
            </el-select>
          </div>
          <div class="wf-fields">
            <div v-for="f in actionMeta(editingStep.action).fields" :key="f.key" class="wf-field" :class="{ 'wf-field-wide': ['textarea', 'file', 'daterange'].includes(f.type) }">
              <span class="wf-label">{{ f.label }}</span>
              <el-input v-if="f.type === 'text'" v-model="editingStep.config[f.key]" size="small" :placeholder="f.placeholder || ''"></el-input>
              <el-input v-else-if="f.type === 'textarea'" v-model="editingStep.config[f.key]" type="textarea" :rows="f.rows || 2" :placeholder="f.placeholder || ''"></el-input>
              <el-input v-else-if="f.type === 'date'" v-model="editingStep.config[f.key]" type="date" value-format="YYYY-MM-DD" size="small" style="width:180px"></el-input>
              <el-date-picker v-else-if="f.type === 'daterange'" v-model="editingStep.config[f.key]" type="daterange"
                value-format="YYYY-MM-DD" range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期"
                size="small" style="width:360px" :clearable="true"></el-date-picker>
              <el-input-number v-else-if="f.type === 'number'" v-model="editingStep.config[f.key]" size="small" :min="f.min ?? 0" :max="f.max ?? 9999" controls-position="right" style="width:150px"></el-input-number>
              <el-select v-else-if="f.type === 'select'" v-model="editingStep.config[f.key]" size="small" style="width:180px">
                <el-option v-for="o in f.options" :key="o.value" :label="o.label" :value="o.value"></el-option>
              </el-select>
              <el-checkbox v-else-if="f.type === 'checkbox'" v-model="editingStep.config[f.key]" size="small"></el-checkbox>
              <div v-else-if="f.type === 'file'" class="wf-file-box">
                <input type="file" :accept="f.accept || ''" @change="onFileChange(editingStep, f.key, $event)" />
                <span v-if="editingStep.config._fileNames && editingStep.config._fileNames[f.key]" class="wf-hint">{{ editingStep.config._fileNames[f.key] }}</span>
              </div>
            </div>
          </div>
        </template>
        <template #footer>
          <el-button size="small" :disabled="editorIndex <= 0" @click="moveEditingStep(-1)">上移</el-button>
          <el-button size="small" :disabled="editorIndex >= workflow.steps.length - 1" @click="moveEditingStep(1)">下移</el-button>
          <el-button size="small" type="danger" @click="removeEditingStep">删除步骤</el-button>
          <el-button size="small" type="primary" @click="editorVisible = false">完成</el-button>
        </template>
      </el-dialog>
    </el-card>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script lang="ts">
// @ts-nocheck
import { ElMessage, ElMessageBox } from 'element-plus';
import TimeExtractPanel from './TimeExtractPanel.vue';
import JiraLookupPanel from './JiraLookupPanel.vue';

const PROJECT = 'VCS_Info4.0_High_Platform_PATAC_Jira';
const STORAGE_KEY = 'flow_factory_workflows_v1';

const ACTIONS = [
  { group: 'Jira查询', value: 'jira_lookup', label: 'Jira查询（JQL / Jira号）', sourceable: true,
    fields: [{ key: 'query', label: 'Jira号或JQL', type: 'textarea', rows: 2, placeholder: '多个 Jira 号用逗号/空格/换行分隔，或输入 JQL' }, { key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }],
    defaults: { query: '', load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_today', label: '今日新增Bug', sourceable: false, fields: [{ key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }], defaults: { load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_yesterday', label: '昨日新增Bug', sourceable: false, fields: [{ key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }], defaults: { load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_week', label: '本周新增Bug', sourceable: false, fields: [{ key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }], defaults: { load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_lastweek', label: '上周新增Bug', sourceable: false, fields: [{ key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }], defaults: { load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_range', label: '时间段查询', sourceable: false,
    fields: [{ key: 'date_range', label: '时间范围', type: 'daterange' }, { key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }],
    defaults: { date_range: [], load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_description', label: '描述查Jira号', sourceable: false,
    fields: [{ key: 'text', label: '问题描述 / 关键字', type: 'textarea', rows: 2, placeholder: '用 summary 匹配问题描述' }, { key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }],
    defaults: { text: '', load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_table', label: '表格查询', sourceable: false,
    fields: [{ key: 'date_range', label: '时间范围', type: 'daterange' }, { key: 'filter_ai', label: '过滤已有AI初步分析结果', type: 'checkbox' }, { key: 'load_cloud_cache', label: '补充云端缓存', type: 'checkbox' }],
    defaults: { date_range: [], filter_ai: true, load_cloud_cache: false } },
  { group: 'Jira查询', value: 'jira_cloud_cache', label: '补充云端缓存（读取云端时间）', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2, placeholder: '不选输入来源时使用' }],
    defaults: { keys: '' } },

  { group: '时间批量提取', value: 'time_extract_manual', label: 'JQL / 手动提取', sourceable: true,
    fields: [
      { key: 'jql', label: 'JQL', type: 'textarea', rows: 2, placeholder: '输入 JQL，或选择输入来源' },
      { key: 'bugids', label: '手动 Jira号', type: 'textarea', rows: 2, placeholder: 'Jira号用逗号/换行分隔' },
      { key: 'skip_cached', label: '跳过已有缓存', type: 'checkbox' },
      { key: 'filter_ai_preliminary', label: '过滤AI初步分析结果', type: 'checkbox' },
      { key: 'ignore_archive_limit', label: '忽略压缩包大小限制', type: 'checkbox' },
      { key: 'skip_log_download', label: '跳过日志下载', type: 'checkbox' },
    ],
    defaults: { jql: '', bugids: '', skip_cached: true, filter_ai_preliminary: true, ignore_archive_limit: false, skip_log_download: false } },
  { group: '时间批量提取', value: 'time_extract_table', label: '表格提取', sourceable: false,
    fields: [{ key: 'file', label: '上传表格文件', type: 'file', accept: '.xlsx,.xls,.csv' }, { key: 'status_filter', label: '状态筛选（可选）', type: 'text', placeholder: '例如 Closed,Resolved' }],
    defaults: { status_filter: '' } },
  { group: '时间批量提取', value: 'time_extract_link', label: '链接提取', sourceable: false,
    fields: [{ key: 'url', label: '云端表格链接', type: 'text', placeholder: 'https://.../base/...?table=...' }, { key: 'table_id', label: '数据表 ID（可选）', type: 'text', placeholder: '不填则自动使用第一个数据表' }],
    defaults: { url: '', table_id: '' } },
  { group: '时间批量提取', value: 'time_modify_read', label: '时间修改（读取云端时间）', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2 }, { key: 'include_error_mapping', label: '读取最新错误映射', type: 'checkbox' }],
    defaults: { keys: '', include_error_mapping: true } },

  { group: '功能测试', value: 'batch_search', label: '批量执行-搜索JQL', sourceable: false,
    fields: [{ key: 'jql', label: 'JQL', type: 'textarea', rows: 2, default: '' }], defaults: { jql: '' } },
  { group: '功能测试', value: 'batch_filter', label: '批量执行-过滤', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2 },
      { key: 'filter_all', label: '过滤所有已存在', type: 'checkbox' },
      { key: 'filter_pc_only', label: '过滤 PC 已存在', type: 'checkbox' },
      { key: 'filter_online_only', label: '过滤线上已存在', type: 'checkbox' },
      { key: 'filter_ai_preliminary', label: '过滤AI初步分析结果', type: 'checkbox' },
      { key: 'filter_existing_success', label: '过滤已成功', type: 'checkbox' }],
    defaults: { keys: '', filter_all: false, filter_pc_only: false, filter_online_only: false, filter_ai_preliminary: false, filter_existing_success: false } },
  { group: '功能测试', value: 'batch_sample', label: '批量执行-抽样', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2 }, { key: 'sample_count', label: '抽样数量', type: 'number', min: 1, max: 500 }],
    defaults: { keys: '', sample_count: 5 } },
  { group: '功能测试', value: 'batch_run', label: '批量执行-提交执行', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2 },
      { key: 'analysis_concurrency', label: '分析并发数', type: 'number', min: 1, max: 50 },
      { key: 'download_concurrency', label: '下载并发数', type: 'number', min: 1, max: 20 },
      { key: 'model', label: '模型', type: 'text' }, { key: 'trigger_source', label: '触发来源', type: 'text' }, { key: 'software_version', label: '软件版本', type: 'text' }],
    defaults: { keys: '', analysis_concurrency: 10, download_concurrency: 4, model: 'deepseek-v-pro', trigger_source: 'PC', software_version: '' } },
  { group: '功能测试', value: 'batch_single', label: '单个执行', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2 },
      { key: 'exec_mode', label: '执行模式', type: 'select', options: [{ label: 'PC', value: 'pc' }, { label: '线上', value: 'online' }] },
      { key: 'trigger_time', label: '问题发生时间（无来源时使用）', type: 'text', placeholder: 'YYYY-MM-DD HH:mm:ss' }],
    defaults: { keys: '', exec_mode: 'pc', trigger_time: '' } },
  { group: '功能测试', value: 'form_upload', label: '表单执行-解析文件', sourceable: false,
    fields: [{ key: 'file', label: '上传表格文件', type: 'file', accept: '.xlsx,.xls,.csv' }], defaults: {} },
  { group: '功能测试', value: 'form_exec', label: '表单执行-执行', sourceable: true,
    fields: [{ key: 'keys', label: 'Jira号（手动输入）', type: 'textarea', rows: 2 },
      { key: 'sample_count', label: '抽样数量', type: 'number', min: 1, max: 500 },
      { key: 'exec_mode', label: '执行模式', type: 'select', options: [{ label: 'PC', value: 'pc' }, { label: '线上', value: 'online' }] },
      { key: 'analysis_concurrency', label: '分析并发数', type: 'number', min: 1, max: 50 },
      { key: 'download_concurrency', label: '下载并发数', type: 'number', min: 1, max: 20 },
      { key: 'model', label: '模型', type: 'text' }, { key: 'trigger_source', label: '触发来源', type: 'text' }],
    defaults: { keys: '', sample_count: 5, exec_mode: 'pc', analysis_concurrency: 10, download_concurrency: 4, model: 'deepseek-v-pro', trigger_source: 'PC' } },
];

const ACTION_MAP = Object.fromEntries(ACTIONS.map(a => [a.value, a]));
let WORKFLOW_ABORT = null;

function defaultConfig(meta) {
  const cfg = {};
  for (const f of meta.fields || []) {
    cfg[f.key] = f.default !== undefined ? f.default : (meta.defaults && meta.defaults[f.key] !== undefined ? meta.defaults[f.key] : (f.type === 'checkbox' ? false : (f.type === 'number' ? 0 : '')));
  }
  return cfg;
}

function parseJiraKeys(text) {
  const out = [];
  const seen = new Set();
  for (const m of String(text || '').matchAll(/VCU-\d+/gi)) {
    const k = m[0].toUpperCase();
    if (!seen.has(k)) { seen.add(k); out.push(k); }
  }
  return out;
}

function escapeJql(text) {
  return String(text || '').replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

function datePlusOne(s) {
  if (!s) return '';
  const parts = String(s).split('-');
  if (parts.length !== 3) return '';
  const y = Number(parts[0]);
  const m = Number(parts[1]);
  const day = Number(parts[2]);
  if (!y || !m || !day) return '';
  const d = new Date(y, m - 1, day + 1);
  return `${d.getFullYear()}/${String(d.getMonth() + 1).padStart(2, '0')}/${String(d.getDate()).padStart(2, '0')}`;
}

function rowKey(row) {
  return String(row && (row.key || row.bugid || row['jira号'] || row['Jira号'] || row['JIRA号']) || '').trim();
}

function rowTime(row) {
  return String(row && (row.time || row.current_time || row['问题发生时间'] || row.trigger_time || row.exec_time) || '').trim();
}

async function requestJson(url, payload = {}, isForm = false) {
  const opts = { method: 'POST' };
  if (WORKFLOW_ABORT) opts.signal = WORKFLOW_ABORT.signal;
  if (isForm) {
    opts.body = payload;
  } else {
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(payload || {});
  }
  const resp = await fetch(url, opts);
  const text = await resp.text();
  let body = {};
  try { body = JSON.parse(text); } catch { body = { ok: resp.ok, message: text.slice(0, 200) }; }
  if (!resp.ok || body.ok === false) throw new Error(body.message || `HTTP ${resp.status}`);
  return body;
}

async function streamSSE(url, payload, isForm = false, onEvent = null) {
  const opts = { method: 'POST' };
  if (WORKFLOW_ABORT) opts.signal = WORKFLOW_ABORT.signal;
  if (isForm) {
    opts.body = payload;
  } else {
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(payload || {});
  }
  const resp = await fetch(url, opts);
  if (!resp.ok) {
    const text = await resp.text().catch(() => '');
    throw new Error(text.slice(0, 200) || `HTTP ${resp.status}`);
  }
  const contentType = resp.headers.get('content-type') || '';
  if (!contentType.includes('text/event-stream')) {
    const text = await resp.text();
    let body = null;
    try { body = JSON.parse(text); } catch { /* ignore */ }
    if (body && body.ok === false) throw new Error(body.message || '执行失败');
    throw new Error((body && body.message) || text.slice(0, 200) || '接口没有返回流式结果');
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let streamError = '';
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split(/\r?\n\r?\n/);
    buffer = parts.pop() || '';
    for (const part of parts) {
      const dataLine = part.split(/\r?\n/).find(l => l.startsWith('data: '));
      if (!dataLine) continue;
      let evt;
      try { evt = JSON.parse(dataLine.slice(6)); } catch { continue; }
      if (evt.type === 'error') streamError = evt.message || '执行失败';
      if (onEvent) onEvent(evt);
    }
  }
  if (streamError) throw new Error(streamError);
}

export default {
  name: 'WorkflowFactoryPanel',
  components: { TimeExtractPanel, JiraLookupPanel },
  data() {
    return {
      workflow: { name: '未命名流程', steps: [] },
      actionPick: 'jira_lookup',
      running: false,
      stopRequested: false,
      continueOnError: false,
      results: {},
      savedList: [],
      savedId: '',
      stepSeq: 1,
      expandedResultId: '',
      flowTab: 'add',
      editorVisible: false,
      editingStep: null,
      editorIndex: 0,
      resultFilter: { keyword: '', field: '', value: '' },
    };
  },
  computed: {
    actionTree() {
      const pages = [];
      for (const a of ACTIONS) {
        const pageLabel = this.actionPage(a.value);
        const subLabel = this.actionSubpage(a.value);
        let page = pages.find(p => p.label === pageLabel);
        if (!page) { page = { value: pageLabel, label: pageLabel, children: [] }; pages.push(page); }
        let sub = page.children.find(s => s.label === subLabel);
        if (!sub) { sub = { value: `${pageLabel}-${subLabel}`, label: subLabel, children: [] }; page.children.push(sub); }
        sub.children.push({ value: a.value, label: a.label });
      }
      return pages;
    },
    actionGroups() {
      const groups = [];
      for (const a of ACTIONS) {
        let g = groups.find(x => x.label === a.group);
        if (!g) { g = { label: a.group, actions: [] }; groups.push(g); }
        g.actions.push(a);
      }
      return groups;
    },
    lastStep() {
      const steps = this.workflow.steps || [];
      return steps.length ? steps[steps.length - 1] : null;
    },
    selectedResultStep() {
      if (!this.expandedResultId) return null;
      return (this.workflow.steps || []).find(s => s.id === this.expandedResultId) || null;
    },
    selectedResultIndex() {
      return (this.workflow.steps || []).findIndex(s => s.id === this.expandedResultId);
    },
    selectedResultStepKeys() {
      const step = this.selectedResultStep;
      if (!step) return '';
      const r = this.results[step.id];
      return Array.from(new Set(((r && r.rows) || []).map(rowKey).filter(Boolean))).join(',');
    },
    selectedResultStepQuery() {
      const step = this.selectedResultStep;
      if (!step) return '';
      const r = this.results[step.id];
      return (r && r.meta && r.meta.query) || String(step.config.query || '');
    },
    lastStepKeys() {
      const step = this.lastStep;
      if (!step) return '';
      const r = this.results[step.id];
      if (!r) return '';
      return Array.from(new Set((r.rows || []).map(rowKey).filter(Boolean))).join(',');
    },
    lastJiraQuery() {
      const step = this.lastStep;
      if (!step) return '';
      const r = this.results[step.id];
      return (r && r.meta && r.meta.query) || String(step.config.query || '');
    },
  },
  mounted() {
    try { this.savedList = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]') || []; } catch { this.savedList = []; }
  },
  methods: {
    actionMeta(value) { return ACTION_MAP[value] || ACTIONS[0]; },
    actionPage(action) {
      const meta = this.actionMeta(action);
      return meta.group;
    },
    actionSubpage(action) {
      if (action === 'jira_table') return '表格查询';
      if (['time_extract_manual'].includes(action)) return 'JQL / 手动提取';
      if (action === 'time_extract_table') return '表格提取';
      if (action === 'time_extract_link') return '链接提取';
      if (action === 'time_modify_read') return '时间修改';
      if (['batch_search', 'batch_filter', 'batch_sample', 'batch_run'].includes(action)) return '批量执行';
      if (action === 'batch_single') return '单个执行';
      if (['form_upload', 'form_exec'].includes(action)) return '表单执行';
      return 'Jira查询';
    },
    stepSummary(step) {
      const meta = this.actionMeta(step.action);
      let sourceText = '手动输入';
      if (step.source && step.source !== 'manual') {
        const index = this.workflow.steps.indexOf(step);
        const opt = this.sourceOutputOptions(index).find(o => o.value === step.source);
        sourceText = opt ? opt.label.replace(/^步骤 \d+ · /, '') : '复用上游输出';
      }
      return `${meta.group} · ${sourceText}`;
    },
    openStepEditor(step) {
      this.editingStep = step;
      this.editorIndex = this.workflow.steps.indexOf(step);
      this.editorVisible = true;
    },
    moveEditingStep(delta) {
      const idx = this.workflow.steps.indexOf(this.editingStep);
      if (idx < 0) return;
      this.moveStep(idx, delta);
      this.editorIndex = this.workflow.steps.indexOf(this.editingStep);
    },
    async removeEditingStep() {
      const idx = this.workflow.steps.indexOf(this.editingStep);
      if (idx < 0) return;
      await this.removeStep(idx);
      this.editorIndex = this.workflow.steps.indexOf(this.editingStep);
      if (this.editorIndex < 0) this.editorVisible = false;
    },
    filteredResultRows(step) {
      const rows = (this.results[step.id] && this.results[step.id].rows) || [];
      const keyword = String(this.resultFilter.keyword || '').trim().toLowerCase();
      const field = this.resultFilter.field || '';
      const value = String(this.resultFilter.value || '').trim().toLowerCase();
      return rows.filter((row) => {
        if (keyword && !Object.values(row || {}).some(v => String(v ?? '').toLowerCase().includes(keyword))) return false;
        if (field && value && !String(row?.[field] ?? '').toLowerCase().includes(value)) return false;
        return true;
      });
    },
    stepResultKeys(step) {
      const r = this.results[step.id];
      return Array.from(new Set(((r && r.rows) || []).map(rowKey).filter(Boolean))).join(',');
    },
    stepResultQuery(step) {
      const r = this.results[step.id];
      return (r && r.meta && r.meta.query) || String(step.config.query || '');
    },
    actionOutputs(action) {
      const meta = this.actionMeta(action);
      if (['jira_cloud_cache', 'time_modify_read'].includes(action)) {
        return [{ key: 'keys', label: '全部Key' }, { key: 'timeKeys', label: '有时间Key' }, { key: 'rows', label: '结果表格' }];
      }
      if (meta.group === 'Jira查询') {
        return [
          { key: 'keys', label: '复制所有Key' },
          { key: 'pendingKeys', label: '待执行Key' },
          { key: 'pendingCachedKeys', label: '待执行有缓存Key' },
          { key: 'pendingUncachedKeys', label: '待执行无缓存Key' },
          { key: 'cachedKeys', label: '有缓存Key' },
          { key: 'analyzedKeys', label: '已分析Key' },
          { key: 'rows', label: '查询结果' },
        ];
      }
      if (meta.group === '时间批量提取') {
        const outs = [{ key: 'keys', label: '全部Key' }, { key: 'hitKeys', label: '命中时间Key' }, { key: 'rows', label: '结果表格' }];
        if (action === 'time_extract_manual') outs.splice(2, 0, { key: 'jiraFieldKeys', label: 'JIRA字段来源Key' });
        return outs;
      }
      if (['batch_run', 'batch_single', 'form_exec'].includes(action)) {
        return [{ key: 'successKeys', label: '成功Key' }, { key: 'keys', label: '全部Key' }, { key: 'rows', label: '结果表格' }];
      }
      return [{ key: 'keys', label: '全部Key' }, { key: 'rows', label: '结果表格' }];
    },
    sourceOutputOptions(index) {
      const opts = [];
      for (let i = 0; i < index; i++) {
        const prev = this.workflow.steps[i];
        for (const o of this.actionOutputs(prev.action)) {
          opts.push({
            label: `步骤 ${i + 1} · ${prev.name} / ${o.label}`,
            value: `step:${prev.id}:${o.key}`,
          });
        }
      }
      return opts;
    },
    outputValueFor(result, key) {
      const rows = (result && result.rows) || [];
      const uniq = (arr) => Array.from(new Set(arr.filter(Boolean)));
      if (key === 'rows') return rows;
      if (key === 'keys' || key === 'selectedKeys') return uniq(rows.map(rowKey));
      if (key === 'pendingKeys') return uniq(rows.filter(r => !r.has_ai_preliminary).map(rowKey));
      if (key === 'pendingCachedKeys') return uniq(rows.filter(r => !r.has_ai_preliminary && r.has_cloud_cache).map(rowKey));
      if (key === 'pendingUncachedKeys') return uniq(rows.filter(r => !r.has_ai_preliminary && !r.has_cloud_cache).map(rowKey));
      if (key === 'cachedKeys') return uniq(rows.filter(r => r.has_cloud_cache).map(rowKey));
      if (key === 'analyzedKeys') return uniq(rows.filter(r => r.has_ai_preliminary).map(rowKey));
      if (key === 'hitKeys' || key === 'timeKeys') return uniq(rows.filter(rowTime).map(rowKey));
      if (key === 'jiraFieldKeys') return uniq(rows.filter(r => String(r.source || '').includes('JIRA字段')).map(rowKey));
      if (key === 'successKeys') return uniq(rows.filter(r => r['执行结果'] === '成功' || r.status === 'success').map(rowKey));
      return [];
    },
    outputValue(step, key) {
      return this.outputValueFor(this.results[step.id], key);
    },
    outputPreview(step, key) {
      const val = this.outputValue(step, key);
      if (Array.isArray(val)) {
        if (!val.length) return '0 条';
        if (typeof val[0] === 'object') return `${val.length} 条`;
        return `${val.length} 个：${val.slice(0, 3).join(', ')}${val.length > 3 ? ' ...' : ''}`;
      }
      if (val && typeof val === 'object') return `${Object.keys(val).length} 项`;
      return String(val ?? '');
    },
    async copyOutput(step, key) {
      const val = this.outputValue(step, key);
      const keys = Array.isArray(val) ? Array.from(new Set(val.map(v => typeof v === 'string' ? v : rowKey(v)).filter(Boolean))) : [];
      if (!keys.length) return ElMessage.warning('该输出没有可复制的 Jira 号');
      try {
        await navigator.clipboard.writeText(keys.join(','));
        ElMessage.success(`已复制 ${keys.length} 个 Key`);
      } catch {
        ElMessage.error('复制失败');
      }
    },
    actionInputField(action) {
      if (action === 'jira_lookup') return 'query';
      if (action === 'time_extract_manual') return 'bugids';
      return 'keys';
    },
    resolveSourceKeys(step, index) {
      if (!step.source || step.source === 'manual') return null;
      const srcResult = this.sourceResult(step, index);
      if (!srcResult) return null;
      const ref = String(step.source);
      const parts = ref.split(':');
      const outKey = parts[2] || 'keys';
      const raw = this.outputValueFor(srcResult, outKey);
      if (Array.isArray(raw)) {
        const keys = raw.map(v => typeof v === 'string' ? v : rowKey(v)).filter(Boolean);
        return Array.from(new Set(keys));
      }
      if (raw && typeof raw === 'object') return Object.keys(raw);
      return [];
    },
    applySourceToConfig(step, index) {
      if (!step.source || step.source === 'manual') return;
      const keys = this.resolveSourceKeys(step, index);
      if (keys && keys.length) {
        step.config[this.actionInputField(step.action)] = keys.join(',');
        if (step.action === 'time_extract_manual') step.config.jql = '';
      }
    },
    jiraQueryAction(action) {
      return ['jira_lookup', 'jira_today', 'jira_yesterday', 'jira_week', 'jira_lastweek', 'jira_range', 'jira_description'].includes(action);
    },
    previousStepOptions(index) {
      return this.workflow.steps.slice(0, index).map((s, i) => ({ id: s.id, no: i + 1, name: s.name }));
    },
    addStep() {
      const meta = this.actionMeta(this.actionPick);
      const id = 'step_' + Date.now() + '_' + (this.stepSeq++);
      this.workflow.steps.push({
        id, action: meta.value, name: meta.label, source: 'manual', showOutput: true,
        status: 'idle', config: defaultConfig(meta),
      });
    },
    onActionChange(step) {
      const meta = this.actionMeta(step.action);
      step.name = meta.label;
      step.source = 'manual';
      step.status = 'idle';
      step.config = defaultConfig(meta);
      delete this.results[step.id];
      if (this.expandedResultId === step.id) this.expandedResultId = '';
    },
    moveStep(index, delta) {
      const to = index + delta;
      if (to < 0 || to >= this.workflow.steps.length) return;
      const arr = this.workflow.steps;
      [arr[index], arr[to]] = [arr[to], arr[index]];
    },
    toggleResult(step) {
      if (this.expandedResultId === step.id) {
        this.expandedResultId = '';
      } else {
        this.expandedResultId = step.id;
        this.resultFilter = { keyword: '', field: '', value: '' };
      }
    },
    onShowOutputChange(step) {
      if (!step.showOutput && this.expandedResultId === step.id) this.expandedResultId = '';
    },
    defaultLastResultId() {
      const candidates = this.workflow.steps.filter(s => s.showOutput && this.results[s.id]);
      return candidates.length ? candidates[candidates.length - 1].id : '';
    },
    async removeStep(index) {
      try {
        await ElMessageBox.confirm('确定删除这个步骤吗？', '删除步骤', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' });
      } catch { return; }
      const id = this.workflow.steps[index].id;
      this.workflow.steps.splice(index, 1);
      delete this.results[id];
      if (this.expandedResultId === id) this.expandedResultId = '';
    },
    onFileChange(step, key, event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      step.config[key] = file;
      if (!step.config._fileNames) step.config._fileNames = {};
      step.config._fileNames[key] = file.name;
    },
    newWorkflow() {
      this.workflow = { name: '未命名流程', steps: [] };
      this.results = {};
      this.savedId = '';
      this.expandedResultId = '';
    },
    saveWorkflow() {
      if (!this.workflow.name.trim()) return ElMessage.warning('请输入流程名称');
      const clean = JSON.parse(JSON.stringify({
        id: this.savedId || ('wf_' + Date.now()),
        name: this.workflow.name.trim(),
        steps: this.workflow.steps.map(s => ({ ...s, config: Object.fromEntries(Object.entries(s.config || {}).filter(([k]) => k !== '_fileNames' && !(s.config[k] instanceof File))) })),
      }));
      const idx = this.savedList.findIndex(s => s.id === clean.id);
      if (idx >= 0) this.savedList.splice(idx, 1, clean); else this.savedList.unshift(clean);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(this.savedList));
      this.savedId = clean.id;
      ElMessage.success('流程已保存到本机');
    },
    loadSaved(id) {
      if (!id) return;
      const saved = this.savedList.find(s => s.id === id);
      if (!saved) return;
      this.workflow = JSON.parse(JSON.stringify({ name: saved.name, steps: saved.steps || [] }));
      for (const s of this.workflow.steps) {
        s.status = 'idle';
        const meta = this.actionMeta(s.action);
        const cfg = defaultConfig(meta);
        Object.assign(cfg, s.config || {});
        if (!Array.isArray(cfg.date_range) && cfg.date_from && cfg.date_to) cfg.date_range = [cfg.date_from, cfg.date_to];
        s.config = cfg;
      }
      this.results = {};
      this.expandedResultId = '';
    },
    async deleteSavedWorkflow() {
      if (!this.savedId) return ElMessage.warning('请先选择要删除的流程');
      const saved = this.savedList.find(s => s.id === this.savedId);
      if (!saved) return;
      try {
        await ElMessageBox.confirm(`确定删除流程「${saved.name}」吗？删除后无法恢复。`, '删除流程', {
          type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消', confirmButtonClass: 'el-button--danger',
        });
      } catch { return; }
      this.savedList = this.savedList.filter(s => s.id !== this.savedId);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(this.savedList));
      this.newWorkflow();
      ElMessage.success('流程已删除');
    },
    async runWorkflow() {
      if (this.running || !this.workflow.steps.length) return;
      this.running = true;
      this.stopRequested = false;
      this.results = {};
      this.expandedResultId = '';
      this.resultFilter = { keyword: '', field: '', value: '' };
      WORKFLOW_ABORT = new AbortController();
      try {
        for (let i = 0; i < this.workflow.steps.length; i++) {
          const step = this.workflow.steps[i];
          if (this.stopRequested) { step.status = 'skipped'; continue; }
          step.status = 'running';
          let result;
          try {
            this.applySourceToConfig(step, i);
            result = await this.runStep(step, i);
          } catch (e) {
            result = { ok: false, rows: [], message: String(e?.message || e) };
          }
          this.results[step.id] = result;
          step.status = result.ok ? 'done' : 'error';
          if (!result.ok && !this.continueOnError) break;
        }
        this.expandedResultId = this.defaultLastResultId();
      } finally {
        WORKFLOW_ABORT = null;
        this.running = false;
      }
    },
    stopWorkflow() {
      this.stopRequested = true;
      if (WORKFLOW_ABORT) WORKFLOW_ABORT.abort();
    },
    sourceResult(step, index) {
      if (step.source === 'prev' && index > 0) return this.results[this.workflow.steps[index - 1].id] || null;
      if (String(step.source || '').startsWith('step:')) {
        const parts = String(step.source).split(':');
        return this.results[parts[1]] || null;
      }
      return null;
    },
    inputKeys(step, index, manualField = 'keys') {
      if (manualField === 'query') return parseJiraKeys(step.config.query || '');
      if (manualField === 'bugids') return parseJiraKeys(step.config.bugids || step.config.jql || '');
      return parseJiraKeys(step.config[manualField] || '');
    },
    normalizeJiraRows(rows) {
      return (rows || []).map((r) => ({
        ...r,
        has_ai_preliminary: r.has_ai_preliminary !== undefined
          ? r.has_ai_preliminary
          : !!(r['AI初步分析结果'] && r['AI初步分析结果'] !== '-'),
      }));
    },
    async enrichCloudCache(rows) {
      const keys = Array.from(new Set((rows || []).map(rowKey).filter(Boolean)));
      if (!keys.length) return rows;
      const body = await requestJson('/api/trigger_time/batch_read', { bugids: keys, cache_only: true, include_error_mapping: false });
      const cached = new Set(((body.data && body.data.rows) || []).filter(r => r.current_time).map(r => String(r.bugid || '').trim()));
      return (rows || []).map(r => ({ ...r, has_cloud_cache: cached.has(rowKey(r)) }));
    },
    async runStep(step, index) {
      const c = step.config || {};
      const action = step.action;
      if (action === 'jira_lookup') {
        const query = String(c.query || '').trim();
        if (!query) throw new Error('请输入 Jira 号或 JQL');
        const body = await requestJson('/api/test/jira_lookup', { query });
        const data = body.data || {};
        let rows = this.normalizeJiraRows(data.rows || []);
        if (c.load_cloud_cache) rows = await this.enrichCloudCache(rows);
        return { ok: true, rows, message: body.message || `查询 ${data.rows?.length || 0} 条`, meta: { errors: data.errors || [], query } };
      }
      if (action.startsWith('jira_') && ['jira_today', 'jira_yesterday', 'jira_week', 'jira_lastweek', 'jira_range', 'jira_description'].includes(action)) {
        const queries = {
          jira_today: `created >= startOfDay() AND issuetype = "bug" AND project = ${PROJECT}`,
          jira_yesterday: `created >= startOfDay("-1d") AND created <= endOfDay("-1d") AND issuetype = "bug" AND project = ${PROJECT} ORDER BY cf[10603] ASC`,
          jira_week: `created >= startOfWeek() AND issuetype = "bug" AND project = ${PROJECT}`,
          jira_lastweek: `created >= startOfWeek(-1) AND created < startOfWeek() AND issuetype = "bug" AND project = ${PROJECT}`,
        };
        let query = queries[action] || '';
        if (action === 'jira_range') {
          const [dateFrom, dateTo] = Array.isArray(c.date_range) ? c.date_range : [c.date_from || '', c.date_to || ''];
          if (!dateFrom || !dateTo) throw new Error('请选择时间范围');
          query = `created >= "${String(dateFrom).replace(/-/g, '/')}" AND created < "${datePlusOne(dateTo)}" AND issuetype = "bug" AND project = ${PROJECT}`;
        }
        if (action === 'jira_description') {
          if (!String(c.text || '').trim()) throw new Error('请输入问题描述或关键字');
          query = `summary ~ "${escapeJql(String(c.text).trim())}" AND project = ${PROJECT}`;
        }
        const body = await requestJson('/api/test/jira_lookup', { query });
        const data = body.data || {};
        let rows = this.normalizeJiraRows(data.rows || []);
        if (c.load_cloud_cache) rows = await this.enrichCloudCache(rows);
        return { ok: true, rows, message: body.message || `查询 ${data.rows?.length || 0} 条`, meta: { errors: data.errors || [], query } };
      }
      if (action === 'jira_table') {
        const [dateFrom, dateTo] = Array.isArray(c.date_range) ? c.date_range : [c.date_from || '', c.date_to || ''];
        const body = await requestJson('/api/test/bitable_vcs_query', { date_from: dateFrom || '', date_to: dateTo || '', filter_ai: !!c.filter_ai });
        const data = body.data || {};
        let rows = this.normalizeJiraRows(data.rows || []);
        if (c.load_cloud_cache) rows = await this.enrichCloudCache(rows);
        return { ok: true, rows, message: body.message || `查询 ${data.rows?.length || 0} 条` };
      }
      if (action === 'jira_cloud_cache' || action === 'time_modify_read') {
        const keys = this.inputKeys(step, index, 'keys');
        if (!keys.length) throw new Error('没有输入 Jira 号');
        const body = await requestJson('/api/trigger_time/batch_read', { bugids: keys, cache_only: true, include_error_mapping: !!c.include_error_mapping });
        const data = body.data || {};
        return { ok: true, rows: data.rows || [], message: body.message || `读取 ${data.rows?.length || 0} 条` };
      }
      if (action === 'time_extract_manual') {
        const keys = parseJiraKeys(c.bugids || '');
        const jql = String(c.jql || '').trim();
        if (!keys.length && !jql) throw new Error('请输入 JQL 或 Jira 号，或选择上一步结果');
        const rows = [];
        let doneMsg = '';
        await streamSSE('/api/trigger/batch_extract_time', {
          jql, bugids: keys, skip_cached: !!c.skip_cached, filter_ai_preliminary: !!c.filter_ai_preliminary,
          ignore_archive_limit: !!c.ignore_archive_limit, skip_log_download: !!c.skip_log_download,
        }, false, evt => {
          if (evt.type === 'progress_batch' && Array.isArray(evt.items)) rows.push(...evt.items);
          if (evt.type === 'done') doneMsg = evt.message || `完成 ${evt.hit || 0}/${evt.total || 0} 命中`;
        });
        return { ok: true, rows, message: doneMsg || `提取 ${rows.length} 条` };
      }
      if (action === 'time_extract_table') {
        if (!(c.file instanceof File)) throw new Error('请先选择表格文件');
        const fd = new FormData();
        fd.append('file', c.file);
        if (c.status_filter) fd.append('filter_statuses', c.status_filter);
        const rows = [];
        let doneMsg = '';
        await streamSSE('/api/trigger/compare_extract_time', fd, true, evt => {
          if (evt.type === 'progress') rows.push(evt);
          if (evt.type === 'done') doneMsg = evt.message || `完成 ${rows.length} 条`;
        });
        return { ok: true, rows, message: doneMsg || `对比 ${rows.length} 条` };
      }
      if (action === 'time_extract_link') {
        if (!String(c.url || '').trim()) throw new Error('请输入云端表格链接');
        const appToken = (String(c.url).match(/\/base\/([A-Za-z0-9]+)/) || [])[1];
        if (!appToken) throw new Error('链接中未找到 base token');
        let tableId = String(c.table_id || '').trim();
        if (!tableId) {
          const tablesBody = await requestJson('/api/trigger/link_tables', { url: c.url });
          const tables = tablesBody.data || [];
          if (!tables.length) throw new Error('没有解析到数据表');
          tableId = tables[0].table_id;
        }
        const rows = [];
        let doneMsg = '';
        await streamSSE('/api/trigger/link_compare', { app_token: appToken, table_id: tableId }, false, evt => {
          if (evt.type === 'progress') rows.push(evt);
          if (evt.type === 'done') doneMsg = evt.message || `完成 ${rows.length} 条`;
        });
        return { ok: true, rows, message: doneMsg || `对比 ${rows.length} 条` };
      }
      if (action === 'batch_search') {
        if (!String(c.jql || '').trim()) throw new Error('请输入 JQL');
        const body = await requestJson('/api/test/batch_ai_search', { jql: c.jql });
        const data = body.data || {};
        return { ok: true, rows: data.rows || [], message: body.message || `搜索 ${data.rows?.length || 0} 条` };
      }
      if (action === 'batch_filter') {
        const keys = this.inputKeys(step, index);
        if (!keys.length) throw new Error('没有输入 Jira 号');
        const body = await requestJson('/api/test/batch_ai_filter', {
          keys, filter_all: !!c.filter_all, filter_pc_only: !!c.filter_pc_only, filter_online_only: !!c.filter_online_only,
          filter_ai_preliminary: !!c.filter_ai_preliminary, filter_existing_success: !!c.filter_existing_success,
        });
        const data = body.data || {};
        return { ok: true, rows: (data.filtered || []).map(k => ({ key: k })), message: body.message || '过滤完成' };
      }
      if (action === 'batch_sample') {
        const keys = this.inputKeys(step, index);
        if (!keys.length) throw new Error('没有输入 Jira 号');
        const body = await requestJson('/api/test/batch_ai_sample', { keys, count: Number(c.sample_count || 5), reset_stop: true });
        const data = body.data || {};
        const times = data.trigger_times || {};
        return { ok: true, rows: (data.selected || []).map(k => ({ key: k, trigger_time: times[k] || '' })), message: body.message || `抽样 ${data.selected_count || 0} 条`, meta: { triggerTimes: times } };
      }
      if (action === 'batch_run') {
        const src = this.sourceResult(step, index);
        const keys = this.inputKeys(step, index);
        if (!keys.length) throw new Error('没有输入 Jira 号');
        const times = (src && src.meta && src.meta.triggerTimes) || {};
        const rows = [];
        let doneMsg = '';
        await streamSSE('/api/test/batch_ai_run', {
          bugids: keys, trigger_times: times, analysis_concurrency: Number(c.analysis_concurrency || 10),
          download_concurrency: Number(c.download_concurrency || 4), model: c.model || 'deepseek-v-pro',
          trigger_source: c.trigger_source || 'PC', software_version: c.software_version || '', continuous: false, dynamic_queue: false,
        }, false, evt => {
          if (evt.type === 'progress') {
            rows.push({ 'jira号': evt.bugid, '执行结果': evt.status === 'success' ? '成功' : '失败', '备注': evt.msg || '', '问题发生时间': evt.exec_time || '', '执行时间': evt.analysis_time || '' });
          }
          if (evt.type === 'done') doneMsg = `完成 ${evt.success || 0}/${evt.total || 0} 成功`;
        });
        return { ok: true, rows, message: doneMsg || `执行 ${rows.length} 条` };
      }
      if (action === 'batch_single') {
        const src = this.sourceResult(step, index);
        const rowsIn = src ? src.rows || [] : [];
        const keys = this.inputKeys(step, index);
        if (!keys.length) throw new Error('没有输入 Jira 号');
        const timeMap = {};
        for (const r of rowsIn) { const k = rowKey(r); const t = rowTime(r); if (k && t) timeMap[k] = t; }
        const rows = [];
        for (const key of keys) {
          const tt = timeMap[key] || String(c.trigger_time || '').trim();
          if (!tt) { rows.push({ 'jira号': key, '执行结果': '失败', '备注': '缺少问题发生时间' }); continue; }
          try {
            const body = await requestJson('/api/test/batch_ai_single', { bugid: key, trigger_time: tt, exec_mode: c.exec_mode || 'pc' });
            rows.push({ 'jira号': key, '执行结果': '成功', '备注': body.message || '' });
          } catch (e) {
            rows.push({ 'jira号': key, '执行结果': '失败', '备注': String(e?.message || e) });
          }
        }
        return { ok: true, rows, message: `提交 ${rows.filter(r => r['执行结果'] === '成功').length}/${rows.length} 条` };
      }
      if (action === 'form_upload') {
        if (!(c.file instanceof File)) throw new Error('请先选择表格文件');
        const fd = new FormData();
        fd.append('file', c.file);
        const body = await requestJson('/api/test/form_upload', fd, true);
        const data = body.data || {};
        return { ok: true, rows: (data.keys || []).map(k => ({ key: k })), message: body.message || `解析 ${data.keys?.length || 0} 条`, meta: { csvTriggerTimes: data.csv_trigger_times || {} } };
      }
      if (action === 'form_exec') {
        const src = this.sourceResult(step, index);
        const keys = this.inputKeys(step, index);
        if (!keys.length) throw new Error('没有输入 Jira 号');
        if (!c.exec_mode) throw new Error('请选择执行模式');
        const rows = [];
        let doneMsg = '';
        await streamSSE('/api/test/form_exec', {
          keys, csv_trigger_times: (src && src.meta && src.meta.csvTriggerTimes) || {}, sample_count: Number(c.sample_count || 5),
          interval_min: 0, total_rounds: 1, exec_mode: c.exec_mode,
          analysis_concurrency: Number(c.analysis_concurrency || 10), download_concurrency: Number(c.download_concurrency || 4),
          model: c.model || 'deepseek-v-pro', trigger_source: c.trigger_source || 'PC',
        }, false, evt => {
          if (evt.type === 'progress') rows.push({ 'jira号': evt.jira号 || evt.bugid || evt.key || '', '执行结果': evt.执行结果 || evt.status || '', '备注': evt.备注 || evt.msg || '' });
          if (evt.type === 'done') doneMsg = evt.message || `完成 ${evt.success || 0}/${evt.total || 0}`;
        });
        return { ok: true, rows, message: doneMsg || `执行 ${rows.length} 条` };
      }
      throw new Error('该功能暂未接入流程执行');
    },
    outputRows(step) {
      const r = this.results[step.id];
      return (r && r.rows ? r.rows : []).slice(0, 30);
    },
    outputColumns(step) {
      const r = this.results[step.id];
      const rows = (r && r.rows ? r.rows : []).slice(0, 20);
      const cols = [];
      for (const row of rows) {
        for (const k of Object.keys(row || {})) {
          if (!['type', 'current', 'total', 'index'].includes(k) && !cols.includes(k)) cols.push(k);
          if (cols.length >= 8) break;
        }
        if (cols.length >= 8) break;
      }
      return cols.length ? cols : ['结果'];
    },
    formatCell(value) {
      if (value === null || value === undefined) return '';
      if (typeof value === 'object') { try { return JSON.stringify(value); } catch { return String(value); } }
      return String(value);
    },
  },
};
</script>

<style scoped>
.wf-page { padding: 2px 0 28px; }
.wf-tabs :deep(.el-tabs__header) { margin-bottom: 12px; }
.wf-tabs :deep(.el-tabs__content) { overflow: visible; }
.wf-shell { border-radius: 10px; }
.wf-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
.wf-title { font-size: 18px; font-weight: 700; color: #303133; }
.wf-subtitle { margin-top: 6px; font-size: 12px; color: #909399; }
.wf-head-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.wf-toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 16px; padding-top: 14px; border-top: 1px solid #ebeef5; }
.wf-toolbar-right { margin-left: auto; display: flex; align-items: center; gap: 10px; }
.wf-workspace { display: block; margin-top: 16px; }
.wf-canvas { min-width: 0; }
.wf-result-card { border-radius: 12px; border-color: #dfe7f1; }
.wf-result-title { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-weight: 700; color: #303133; }
.wf-result-empty { min-height: 180px; }
.wf-step-wrap { position: relative; }
.wf-step-card { border-radius: 12px; border-color: #dfe7f1; position: relative; overflow: hidden; transition: transform .22s ease, box-shadow .22s ease, border-color .22s ease; }
.wf-step-card::before { content: ''; position: absolute; left: 0; top: 0; bottom: 0; width: 4px; background: linear-gradient(180deg, #79a7ff, #2f6fed); opacity: .55; transition: opacity .22s ease; }
.wf-step-card:hover { transform: translateY(-2px); box-shadow: 0 10px 26px rgba(31, 67, 122, .10); border-color: #c9daf3; }
.wf-step-card:hover::before { opacity: 1; }
.wf-step-card.is-open { border-color: #9dbaf0; box-shadow: 0 8px 24px rgba(47, 111, 237, .10); }
.wf-step-card.is-running { border-color: #e6a23c; box-shadow: 0 0 0 2px rgba(230,162,60,.10); }
.wf-step-card.is-error { border-color: #f56c6c; }
.wf-step-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.wf-step-main { display: flex; align-items: center; gap: 12px; min-width: 0; }
.wf-step-index { width: 34px; height: 34px; flex: 0 0 34px; display: grid; place-items: center; border-radius: 10px; color: #fff; font-weight: 800; font-size: 13px; background: linear-gradient(145deg, #5b91ff, #2f6fed); box-shadow: 0 5px 14px rgba(47,111,237,.24); }
.wf-step-copy { min-width: 0; }
.wf-step-name { color: #1f2d3d; font-weight: 700; font-size: 15px; line-height: 1.4; }
.wf-step-desc { margin-top: 3px; color: #909399; font-size: 12px; line-height: 1.4; }
.wf-step-card :deep(.el-card__body) { padding: 14px 16px; }
.wf-step-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.wf-step-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.wf-step-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-top: 14px; }
.wf-label { color: #606266; font-size: 13px; min-width: 72px; }
.wf-hint { color: #909399; font-size: 12px; }
.wf-fields { display: grid; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); gap: 10px 18px; margin-top: 12px; }
.wf-field { display: flex; align-items: flex-start; gap: 8px; min-width: 0; }
.wf-field-wide { grid-column: 1 / -1; }
.wf-field .el-input, .wf-field .el-select { flex: 1; min-width: 0; }
.wf-file-box { display: flex; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
.wf-output { margin-top: 14px; padding-top: 12px; border-top: 1px dashed #dcdfe6; }
.wf-output-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.wf-output-params { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.wf-output-param { display: inline-flex; align-items: center; gap: 6px; }
.wf-output-preview { color: #606266; font-size: 12px; max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.wf-final-panel { margin-top: 20px; padding-top: 16px; border-top: 1px solid #ebeef5; }
.wf-final-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.wf-final-fallback { padding: 6px 0; }
.wf-result-section { margin-top: 20px; padding: 16px; border: 1px solid #dfe8f5; border-radius: 12px; background: #fff; box-shadow: 0 8px 24px rgba(31, 67, 122, .05); }
.wf-result-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.wf-result-header > div { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.wf-result-filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 4px 0 12px; }
.wf-editor-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.wf-connector { display: flex; align-items: center; gap: 8px; justify-content: center; color: #a8abb2; font-size: 12px; padding: 8px 0 6px; }
.wf-connector span { animation: wf-arrow 1.8s ease-in-out infinite; }
.wf-connector-line { height: 1px; width: 72px; background: linear-gradient(90deg, transparent, #c9daf3); }
.wf-connector-line:last-child { transform: scaleX(-1); }
.wf-expand-enter-active, .wf-expand-leave-active { transition: opacity .2s ease, transform .2s ease; }
.wf-expand-enter-from, .wf-expand-leave-to { opacity: 0; transform: translateY(-6px); }
@keyframes wf-arrow { 0%, 100% { transform: translateY(0); opacity: .55; } 50% { transform: translateY(3px); opacity: 1; } }
@media (max-width: 720px) {
  .wf-toolbar-right { margin-left: 0; width: 100%; }
  .wf-fields { grid-template-columns: 1fr; }
}
@media (max-width: 1120px) {
  .wf-result-side { position: static; max-width: none; }
}
</style>
