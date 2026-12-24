<template>
  <div class="test-panel">
    <div style="color:#e6302e;font-size:12px;margin-bottom:8px">※ 请在内网环境下执行测试</div>
    <el-tabs v-model="activeTab" type="border-card" class="batch-tabs">

      <!-- ==================== 批量执行 ==================== -->
      <el-tab-pane label="批量执行" name="batch">
        <!-- ① 查询条件 -->
        <div class="exec-section">
          <div class="section-label">查询条件</div>
          <div class="input-row">
            <el-input v-model="batchAi.jql" placeholder="JQL 查询语句" clearable>
              <template #prepend>JQL</template>
            </el-input>
          </div>
          <div class="preset-bar">
            <el-button size="small" :type="batchAi.jql===p?void 0:'info'"
              v-for="(p,i) in batchAi.jqlPresets" :key="i"
              @click="batchAi.jql=p">{{ batchAi.jqlLabels[i] }}</el-button>
          </div>
        </div>

        <!-- ② 执行模式 -->
        <div class="exec-section">
          <div class="section-label">执行模式</div>
          <div class="action-bar">
            <div class="action-left">
              <el-radio-group v-model="batchAi.execMode" size="default">
                <el-radio value="pc" border @change="setBatchMeta('batchAi','pc')">PC</el-radio>
                <el-radio value="online" border @change="setBatchMeta('batchAi','online')">线上</el-radio>
              </el-radio-group>
              <el-divider direction="vertical" />
              <el-input-number v-model="batchAi.sampleCount" :min="1" :max="500" size="default" style="width:110px" controls-position="right"></el-input-number>
              <span class="field-hint">抽取数量</span>
              <el-checkbox v-model="batchAi.dynamicQueue" :disabled="!batchAi.continuous" size="small">动态队列</el-checkbox>
            </div>
          </div>
          <div class="continuous-bar">
            <el-checkbox v-model="batchAi.continuous">持续执行</el-checkbox>
            <template v-if="batchAi.continuous">
              <span class="param-label">等待方式</span>
              <el-radio-group v-model="batchAi.waitMode" size="small">
                <el-radio-button label="fixed">固定等待</el-radio-button>
                <el-radio-button label="dynamic">动态等待</el-radio-button>
              </el-radio-group>
              <span class="param-label">{{ batchAi.waitMode === 'fixed' ? '间隔' : '最长等待' }}</span>
              <el-input-number v-model="batchAi.interval" :min="1" :max="120" size="small" style="width:90px" controls-position="right"></el-input-number>
              <span class="param-hint">min</span>
              <span v-if="batchAi.waitMode === 'dynamic'" class="param-hint">上一批写入数据沉淀后立即下一轮</span>
              <span class="param-label">轮数</span>
              <el-input-number v-model="batchAi.rounds" :min="2" :max="100" size="small" style="width:90px" controls-position="right"></el-input-number>
            </template>
          </div>
        </div>

        <!-- ③ 过滤选项 -->
        <div v-if="batchAi.execMode === 'pc'" class="exec-section">
          <div class="filter-bar">
            <div class="section-label">过滤选项</div>
            <div class="filter-row">
              <el-checkbox v-model="batchAi.filterExistingSuccess">过滤已存在记录成功case</el-checkbox>
            </div>
          </div>
        </div>
        <div v-else-if="batchAi.execMode === 'online'" class="exec-section">
          <div class="filter-bar">
            <div class="section-label">过滤选项</div>
            <div class="filter-row">
              <el-checkbox v-model="batchAi.filterAiPreliminary">过滤有AI字段数据</el-checkbox>
            </div>
          </div>
        </div>

        <!-- ③.5 过滤结果明细（候选 → 各类去重 → 剩余） -->
        <div v-if="batchAi.filterCounts" class="exec-section">
          <div class="filter-summary">
            <span class="section-label">过滤结果</span>
            <el-tag size="small" type="info">候选 {{ batchAi.filterCounts.total }}</el-tag>
            <span class="fs-sep">→</span>
            <el-tag size="small">表格去重 {{ batchAi.filterCounts.bitable }}</el-tag>
            <el-tag size="small">云端去重 {{ batchAi.filterCounts.cloud }}</el-tag>
            <el-tag size="small" type="warning">AI初步分析 {{ batchAi.filterCounts.ai }}</el-tag>
            <span class="fs-sep">→</span>
            <el-tag size="small" type="success">剩余 {{ batchAi.filterCounts.remaining }}</el-tag>
            <span v-if="batchAi.filterMsg" class="fs-msg">{{ batchAi.filterMsg }}</span>
          </div>
        </div>

        <!-- ④ 测试环境设置 -->
        <div class="exec-section">
          <div class="env-settings">
            <div class="section-label">测试环境设置</div>
            <div v-if="batchAi.execMode === 'pc'" class="params-grid">
              <div class="param-item">
                <span class="param-label">分析并发</span>
                <el-input-number v-model="batchAi.analysisConcurrency" :min="1" :max="50" size="small" style="width:90px" controls-position="right"></el-input-number>
              </div>
              <div class="param-item">
                <span class="param-label">下载并发</span>
                <el-input-number v-model="batchAi.downloadConcurrency" :min="1" :max="20" size="small" style="width:90px" controls-position="right"></el-input-number>
              </div>
              <div class="param-item">
                <span class="param-label">模型</span>
                <el-input v-model="batchAi.model" size="small" style="width:150px"></el-input>
              </div>
              <div class="param-item">
                <span class="param-label">触发来源</span>
                <el-input v-model="batchAi.triggerSource" size="small" style="width:90px" disabled></el-input>
              </div>
              <div class="param-item">
                <span class="param-label required-label">软件版本</span>
                <el-input v-model="batchAi.softwareVersion" size="small" style="width:120px" placeholder="必填" :class="{ 'is-error': !batchAi.softwareVersion }"></el-input>
              </div>
            </div>
            <div v-else-if="batchAi.execMode === 'online'" class="params-grid">
              <div class="param-item">
                <span class="param-label">分析并发</span>
                <el-input-number v-model="batchAi.analysisConcurrency" :min="1" :max="20" size="small" style="width:90px" controls-position="right"></el-input-number>
              </div>
              <div class="param-item">
                <span class="param-label">下载并发</span>
                <el-input-number v-model="batchAi.downloadConcurrency" :min="1" :max="10" size="small" style="width:90px" controls-position="right"></el-input-number>
              </div>
              <div class="param-item">
                <span class="param-label">模型</span>
                <el-input v-model="batchAi.model" size="small" style="width:150px"></el-input>
              </div>
              <div class="param-item">
                <span class="param-label">触发来源</span>
                <el-input v-model="batchAi.triggerSource" size="small" style="width:90px" disabled></el-input>
              </div>
              <div class="param-item">
                <span class="param-label required-label">软件版本</span>
                <el-input v-model="batchAi.softwareVersion" size="small" style="width:120px" placeholder="必填" :class="{ 'is-error': !batchAi.softwareVersion }"></el-input>
              </div>
            </div>
            <div v-else style="font-size:12px;color:#909399">请先选择执行环境（PC 或线上）</div>
            <div v-if="batchAi.execMode" class="env-save-bar">
              <el-button size="small" type="primary" @click="saveEnvSettings">保存设置</el-button>
              <el-tag v-if="batchAi.envSavedMsg" type="success" size="small">{{ batchAi.envSavedMsg }}</el-tag>
            </div>
          </div>
        </div>

        <!-- ⑤ 执行按钮 -->
        <div class="execute-bar">
          <el-button type="primary" size="large" :loading="running.batchOneClick" :disabled="!batchAi.execMode || !batchAi.softwareVersion" @click="batchAiOneClick">
            {{ batchAi.continuous ? `持续执行（${batchAi.rounds} 轮）` : '一键执行' }}
          </el-button>
          <el-button v-if="running.batchOneClick && batchAi.continuous" type="danger" size="large" @click="stopBatchOneClick">停止</el-button>
        </div>
        <el-alert v-if="batchAi.oneClickMsg" :type="batchAi.oneClickError ? 'error' : 'success'" :closable="false" :title="batchAi.oneClickMsg" style="margin-top:10px"></el-alert>
        <div v-if="batchAi.currentRound > 0 && batchAi.continuousRunning" class="round-info">
          <el-tag type="info">当前轮次: {{ batchAi.currentRound }} / {{ batchAi.rounds }}</el-tag>
          <el-tag v-if="batchAi.preSample" :type="batchAi.preSample.ready ? 'success' : (batchAi.preSample.error ? 'danger' : 'warning')" style="margin-left:6px">
            下一轮预提取: {{ batchAi.preSample.ready ? '✅ 就绪' : (batchAi.preSample.error ? '❌ 失败' : '⏳ 提取中') }}
          </el-tag>
        </div>
        <div v-if="running.batchOneClick || batchAi.sampleStats" class="progress-card">
          <div v-if="batchAi.sampleStats" class="stats-row">
            <el-tag type="info" size="small">搜索: {{ batchAi.sampleStats.searched || 0 }}</el-tag>
            <el-tag type="success" size="small">过滤后: {{ batchAi.sampleStats.filtered || 0 }}</el-tag>
            <el-tag type="warning" size="small">抽样: {{ batchAi.sampleStats.sampled || 0 }}</el-tag>
            <el-tag v-if="batchAi.sampleStats.extract_time" type="success" size="small">提取时间: {{ batchAi.sampleStats.extract_time }}</el-tag>
            <el-tag v-if="batchAi.sampleStats.extract_failed" type="warning" size="small">失败跳过: {{ batchAi.sampleStats.extract_failed }}</el-tag>
          </div>
          <div v-if="batchAi.selected.length" class="selected-tags">
            <el-tag v-for="b in batchAi.selected.slice(0,20)" :key="b"
              :type="batchAi.triggerTimes[b] ? 'success' : 'info'" size="small">
              {{ b }}<span v-if="batchAi.triggerTimes[b]" class="time-hint">({{ batchAi.triggerTimes[b] }})</span>
            </el-tag>
            <el-tag v-if="batchAi.selected.length > 20" type="info" size="small">...还有 {{ batchAi.selected.length - 20 }} 条</el-tag>
          </div>
        </div>
        <div v-if="batchAi.runResults.length" style="margin-top:10px;display:flex;justify-content:flex-end">
          <el-button type="success" size="small" plain :icon="CopyDocument" @click="copySuccessJiras('batch')">复制成功Jira号</el-button>
        </div>
        <el-table v-if="batchAi.runResults.length" :data="batchAi.runResults" size="small" stripe border max-height="260" style="margin-top:6px">
          <el-table-column type="index" label="#" width="45"></el-table-column>
          <el-table-column prop="jira号" label="Jira号" width="130"></el-table-column>
          <el-table-column label="结果" width="80">
            <template #default="{row}"><el-tag :type="row['执行结果']==='成功'?'success':'danger'" size="small">{{ row['执行结果'] }}</el-tag></template>
          </el-table-column>
          <el-table-column prop="问题发生时间" label="问题发生时间" width="160" show-overflow-tooltip></el-table-column>
          <el-table-column prop="执行时间" label="执行时间" width="160" show-overflow-tooltip></el-table-column>
          <el-table-column prop="开始时间" label="开始时间" width="160" show-overflow-tooltip></el-table-column>
          <el-table-column prop="备注" label="备注" show-overflow-tooltip></el-table-column>
        </el-table>
        <el-alert v-if="batchAi.runDoneMsg" type="success" :closable="false" :title="batchAi.runDoneMsg" style="margin-top:10px"></el-alert>
      </el-tab-pane>

      <!-- ==================== 单个执行 ==================== -->
      <el-tab-pane label="单个执行" name="single">
        <div class="exec-section">
          <div class="section-label">输入 Jira 号</div>
          <el-input v-model="aiDirect.bugidsRaw" type="textarea" :rows="3"
            placeholder="支持换行、逗号、空格分隔，如：VCU-538942, VCU-200273" @change="parseAiDirectBugids"></el-input>
          <el-tag v-if="aiDirect.parsed.length" type="info" size="small" style="margin-top:8px">已解析 {{ aiDirect.parsed.length }} 个 Jira 号（已去重）</el-tag>
        </div>

        <div v-if="aiDirect.parsed.length" class="exec-section">
          <div class="filter-row">
            <el-checkbox v-model="aiDirect.filterPcSuccess" size="small">过滤 PC 已成功</el-checkbox>
            <el-checkbox v-model="aiDirect.filterAiPreliminary" size="small">过滤AI初步分析结果</el-checkbox>
            <el-button v-if="aiDirect.filterPcSuccess || aiDirect.filterAiPreliminary" type="warning" size="small" :loading="aiDirect.filterLoading" @click="applyAiDirectFilter">应用过滤</el-button>
            <el-tag v-if="aiDirect.filterInfo" type="success" size="small">{{ aiDirect.filterInfo }}</el-tag>
          </div>
        </div>

        <div class="exec-section">
          <div class="action-bar">
            <div class="action-left">
              <el-radio-group v-model="aiDirect.execMode" size="default">
                <el-radio value="pc" border @change="setBatchMeta('aiDirect','pc')">PC</el-radio>
                <el-radio value="online" border @change="setBatchMeta('aiDirect','online')">线上</el-radio>
              </el-radio-group>
              <el-divider direction="vertical" />
              <span class="param-label">提交并发</span>
              <el-input-number v-model="aiDirect.submitConcurrency" :min="1" :max="20" size="small" style="width:90px" controls-position="right"></el-input-number>
              <el-divider direction="vertical" />
              <el-checkbox v-model="aiDirect.filterProblemTime" size="small">查询问题发生时间</el-checkbox>
              <el-button v-if="aiDirect.filterProblemTime && aiDirect.parsed.length" type="info" size="small" :loading="aiDirect.problemTimeLoading" @click="queryVcsProblemTime">查询</el-button>
              <el-tag v-if="aiDirect.problemTimeHit" type="success" size="small">问题时间: {{ aiDirect.problemTimeHit }}/{{ aiDirect.parsed.length }}</el-tag>
            </div>
            <div class="action-right">
              <el-button type="primary" size="large" :loading="running.aiDirectRun" :disabled="!aiDirect.parsed.length || !aiDirect.execMode"
                @click="runAiDirectOneClick">执行（{{ aiDirect.parsed.length }} 条）</el-button>
              <el-button v-if="running.aiDirectRun" type="danger" size="large" @click="stopAiDirectAnalyze">停止</el-button>
              <el-tag v-if="aiDirect.runTotal" type="info" size="small">{{ aiDirect.runDone }} / {{ aiDirect.runTotal }}</el-tag>
            </div>
          </div>

        </div>

        <el-table v-if="aiDirect.timeRows.length" :data="aiDirect.timeRows" size="small" stripe border max-height="200" style="margin-top:10px">
          <el-table-column type="index" label="#" width="45"></el-table-column>
          <el-table-column prop="jira号" label="Jira号" width="130"></el-table-column>
          <el-table-column label="问题发生时间" width="180">
            <template #default="{row}">
              <span :style="row['问题发生时间'] ? 'color:#67c23a' : 'color:#909399'">
                {{ row['问题发生时间'] || '未提取到' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="来源" label="来源" width="100">
            <template #default="{row}">
              <el-tag v-if="row['来源']==='本地'" type="success" size="small">本地缓存</el-tag>
              <el-tag v-else-if="row['来源']==='新提取'" type="warning" size="small">新提取</el-tag>
              <el-tag v-else-if="row['来源']==='问题发生时间'" type="info" size="small" style="color:#409eff">问题时间</el-tag>
              <el-tag v-else type="info" size="small">无</el-tag>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="aiDirect.runResults.length" style="margin-top:10px;display:flex;justify-content:flex-end">
          <el-button type="success" size="small" plain :icon="CopyDocument" @click="copySuccessJiras('direct')">复制成功Jira号</el-button>
        </div>
        <el-table v-if="aiDirect.runResults.length" :data="aiDirect.runResults" size="small" stripe border max-height="260" style="margin-top:6px">
          <el-table-column type="index" label="#" width="45"></el-table-column>
          <el-table-column prop="jira号" label="Jira号" width="130"></el-table-column>
          <el-table-column prop="执行结果" label="结果" width="80">
            <template #default="{row}"><el-tag :type="row['执行结果']==='成功'?'success':'danger'" size="small">{{ row['执行结果'] }}</el-tag></template>
          </el-table-column>
          <el-table-column prop="备注" label="接口返回验证" min-width="220" show-overflow-tooltip></el-table-column>
          <el-table-column prop="问题发生时间" label="问题发生时间" width="160" show-overflow-tooltip></el-table-column>
          <el-table-column prop="执行时间" label="执行时间" width="160" show-overflow-tooltip></el-table-column>
        </el-table>
        <el-alert v-if="aiDirect.runDoneMsg" type="success" :closable="false" :title="aiDirect.runDoneMsg" style="margin-top:10px"></el-alert>
      </el-tab-pane>

      <!-- ==================== 表单执行 ==================== -->
      <el-tab-pane label="表单执行" name="form">
        <!-- ① 上传文件 -->
        <div class="exec-section">
          <div class="section-label">上传表格文件</div>
          <div class="action-bar">
            <div class="action-left" style="gap:12px">
              <el-upload :auto-upload="false" :show-file-list="false" accept=".csv,.xlsx,.xls" :on-change="onFormFileChange">
                <el-button type="primary" size="default">选择文件</el-button>
              </el-upload>
              <span v-if="formExec.fileName" style="font-size:13px;color:#606266">{{ formExec.fileName }}</span>
              <el-tag v-if="formExec.keys.length" type="success" size="small">{{ formExec.keys.length }} 个 Jira 号</el-tag>
              <el-tag v-if="formExec.csvTimeCount" type="info" size="small">{{ formExec.csvTimeCount }} 个有问题发生时间</el-tag>
            </div>
            <div class="action-right">
              <el-button size="default" :loading="formExec.uploading" :disabled="!formExec.rawFile" @click="uploadFormFile">解析文件</el-button>
            </div>
          </div>
          <el-alert v-if="formExec.uploadMsg" :type="formExec.uploadError ? 'error' : 'success'" :closable="false" :title="formExec.uploadMsg" style="margin-top:8px"></el-alert>
        </div>

        <!-- ② 执行配置 -->
        <div v-if="formExec.keys.length" class="exec-section">
          <div class="section-label">执行配置</div>
          <div class="action-bar">
            <div class="action-left">
              <el-radio-group v-model="formExec.execMode" size="default">
                <el-radio value="pc" border @change="setBatchMeta('formExec','pc')">PC</el-radio>
                <el-radio value="online" border @change="setBatchMeta('formExec','online')">线上</el-radio>
              </el-radio-group>
              <el-divider direction="vertical" />
              <el-input-number v-model="formExec.sampleCount" :min="1" :max="500" size="default" style="width:110px" controls-position="right"></el-input-number>
              <span class="field-hint">抽取数量</span>
            </div>
          </div>
          <div class="continuous-bar">
            <el-checkbox v-model="formExec.continuous">持续执行</el-checkbox>
            <template v-if="formExec.continuous">
              <span class="param-label">间隔</span>
              <el-input-number v-model="formExec.interval" :min="1" :max="120" size="small" style="width:90px" controls-position="right"></el-input-number>
              <span class="param-hint">min</span>
              <span class="param-label">轮数</span>
              <el-input-number v-model="formExec.rounds" :min="2" :max="100" size="small" style="width:90px" controls-position="right"></el-input-number>
            </template>
          </div>
          <div class="params-grid" style="margin-top:10px">
            <div class="param-item">
              <span class="param-label">分析并发</span>
              <el-input-number v-model="formExec.analysisConcurrency" :min="1" :max="50" size="small" style="width:90px" controls-position="right"></el-input-number>
            </div>
            <div class="param-item">
              <span class="param-label">下载并发</span>
              <el-input-number v-model="formExec.downloadConcurrency" :min="1" :max="20" size="small" style="width:90px" controls-position="right"></el-input-number>
            </div>
            <div class="param-item">
              <span class="param-label">模型</span>
              <el-input v-model="formExec.model" size="small" style="width:150px"></el-input>
            </div>
            <div class="param-item">
              <span class="param-label">触发来源</span>
              <el-input v-model="formExec.triggerSource" size="small" style="width:90px" disabled></el-input>
            </div>
          </div>
        </div>

        <!-- ③ 执行按钮 -->
        <div v-if="formExec.keys.length" class="execute-bar">
          <el-button type="primary" size="large" :loading="formExec.running" :disabled="!formExec.execMode" @click="startFormExec">
            {{ formExec.continuous ? `持续执行（${formExec.rounds} 轮）` : '一键执行' }}
          </el-button>
          <el-button v-if="formExec.running" type="danger" size="large" @click="stopFormExec">停止</el-button>
        </div>

        <!-- ④ 执行进度 -->
        <el-alert v-if="formExec.doneMsg" :type="formExec.doneError ? 'error' : 'success'" :closable="false" :title="formExec.doneMsg" style="margin-top:10px"></el-alert>
        <div v-if="formExec.currentRound > 0" class="round-info" style="margin-top:8px">
          <el-tag type="info">当前轮次: {{ formExec.currentRound }} / {{ formExec.continuous ? formExec.rounds : 1 }}</el-tag>
        </div>
        <div v-if="formExec.sampleStats" class="progress-card">
          <div class="stats-row">
            <el-tag type="info" size="small">总数: {{ formExec.totalKeys }}</el-tag>
            <el-tag type="success" size="small">缓存命中: {{ formExec.sampleStats.cloud || 0 }}</el-tag>
            <el-tag type="warning" size="small">新提取: {{ formExec.sampleStats.extracted || 0 }}</el-tag>
            <el-tag v-if="formExec.sampleStats.failed" type="danger" size="small">提取失败: {{ formExec.sampleStats.failed }}</el-tag>
          </div>
        </div>
        <!-- 无问题发生时间的 Jira 号 -->
        <div v-if="formExec.noTimeJiras.length" class="progress-card" style="margin-top:6px">
          <div style="font-size:12px;font-weight:600;color:#f56c6c;margin-bottom:4px">无问题发生时间（{{ formExec.noTimeJiras.length }} 个）</div>
          <el-tag v-for="j in formExec.noTimeJiras" :key="j" type="danger" size="small" style="margin:2px">{{ j }}</el-tag>
        </div>
        <!-- 执行结果表格 -->
        <el-table v-if="formExec.results.length" :data="formExec.results" size="small" stripe border max-height="260" style="margin-top:10px">
          <el-table-column type="index" label="#" width="45"></el-table-column>
          <el-table-column prop="jira号" label="Jira号" width="130"></el-table-column>
          <el-table-column label="结果" width="80">
            <template #default="{row}"><el-tag :type="row['执行结果']==='成功'?'success':'danger'" size="small">{{ row['执行结果'] }}</el-tag></template>
          </el-table-column>
          <el-table-column prop="问题发生时间" label="问题发生时间" width="160" show-overflow-tooltip></el-table-column>
          <el-table-column prop="执行时间" label="执行时间" width="160" show-overflow-tooltip></el-table-column>
          <el-table-column prop="备注" label="备注" show-overflow-tooltip></el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script lang="ts">
// @ts-nocheck
import { ElMessage } from 'element-plus';
import { CopyDocument } from '@element-plus/icons-vue';
import { api } from '../composables/utils';
export default {
  name: 'BatchAiPanel',
  data() {
    return {
      activeTab: 'batch',
      running: { batchSearch: false, batchExtract: false, batchFilter: false, batchSample: false, batchRun: false, batchOneClick: false, aiDirectExtract: false, aiDirectRun: false, batchAssess: false },
      batchAiAbort: null,
      aiDirectAbort: null,
      batchAiExtractAbort: null,
      aiDirect: {
        bugidsRaw: '', parsed: [],
        extracting: false, triggerTimes: {}, timeRows: [],
        runResults: [], runTotal: 0, runDone: 0, runDoneMsg: '',
        execMode: '',
        analysisConcurrency: 10, submitConcurrency: 10, downloadConcurrency: 4, model: 'deepseek-v-pro', triggerSource: 'PC', softwareVersion: '',
        filterPcSuccess: false, filterAiPreliminary: false,
        filterLoading: false, filterInfo: '',
        filterProblemTime: false, problemTimeLoading: false, problemTimes: {}, problemTimeHit: 0,
      },
      formExec: {
        rawFile: null, fileName: '', uploading: false, uploadMsg: '', uploadError: false,
        keys: [], csvTriggerTimes: {}, csvTimeCount: 0, totalKeys: 0,
        sampleCount: 10, continuous: false, interval: 5, rounds: 3,
        execMode: '', analysisConcurrency: 10, downloadConcurrency: 4, model: 'deepseek-v-pro', triggerSource: 'PC',
        running: false, abortController: null, currentRound: 0,
        results: [], noTimeJiras: [], sampleStats: null, doneMsg: '', doneError: false,
      },
      batchAi: { jql: 'issuetype = bug AND created >= startOfDay() AND project = VCS_Info4.0_High_Platform_PATAC_Jira', jqlPresets: ['issuetype = bug AND created >= startOfDay() AND project = VCS_Info4.0_High_Platform_PATAC_Jira', 'issuetype = bug AND created >= startOfDay(-1d) AND created <= endOfDay(-1d) AND project = VCS_Info4.0_High_Platform_PATAC_Jira ORDER BY cf[10603] ASC', 'created >= startOfWeek() AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira', 'created >= startOfWeek(-1) AND created < startOfWeek() AND issuetype = "bug" AND project = VCS_Info4.0_High_Platform_PATAC_Jira', 'issuetype = bug AND created >= "2026/10/01" AND project = VCS_Info4.0_High_Platform_PATAC_Jira', 'issuetype = bug AND text ~ "远控" AND text ~ "VCU"', 'issuetype = bug AND text ~ "coreservice" AND text ~ "VCU"', 'issuetype = bug AND text ~ "SGM_Navigation750" AND text ~ "VCU"'], jqlLabels: ['今日新增Bug', '昨日新增Bug', '本周新增Bug', '上周新增Bug', '10月新增未关闭', '远控', 'coreservice', '导航'], sampleCount: 5, filterAllExisting: false, filterPcOnly: false, filterOnlineOnly: false, filterAiPreliminary: false, filterExistingSuccess: false, skipTimeExtraction: false, execMode: '', analysisConcurrency: 10, downloadConcurrency: 4, model: 'deepseek-v-pro', triggerSource: 'PC', softwareVersion: '', envSavedMsg: '', rows: [], searchMsg: '', searchError: false, extractMsg: '', extractError: false, filteredKeys: [], filterMsg: '', filterError: false, filterCounts: null, filterDeduped: false, selected: [], sampleMsg: '', sampleError: false, sampleStats: null, triggerTimes: {}, runResults: [], runTotal: 0, runDone: 0, runDoneMsg: '', oneClickMsg: '', oneClickError: false, extractProgress: 0, extractTotal: 0, extractLocalHit: 0, qualityAssess: null, qualityAssessErr: '', continuous: false, dynamicQueue: false, waitMode: 'fixed', interval: 6, rounds: 10, currentRound: 0, continuousRunning: false, stopRequested: false, preSample: null },
    };
  },
  mounted() {
    this.loadBatchEnv();
  },
  deactivated() {
    // keep-alive 切换走时仅断开 SSE 连接（UI 层面），不通知后端停止
    // 后端批量任务由用户手动停止或执行完毕后自动结束
    const ctrls = [this.batchAiAbort, this.batchAiExtractAbort, this.aiDirectAbort, this.formExec.abortController];
    ctrls.forEach(c => { if (c && !c.signal.aborted) c.abort(); });
  },
  methods: {
    copySuccessJiras(source = 'batch') {
      const results = source === 'batch' ? this.batchAi.runResults : this.aiDirect.runResults;
      const ids = results.filter(r => r['执行结果'] === '成功').map(r => r['jira号']).filter(Boolean);
      if (!ids.length) return ElMessage.warning('无成功记录');
      navigator.clipboard.writeText(ids.join(',')).then(() => ElMessage.success(`已复制 ${ids.length} 个Jira号`)).catch(() => ElMessage.error('复制失败'));
    },
    async loadBatchEnv() {
      // 软件版本等环境设置持久化在后端 config.yaml，页面打开时自动回填
      try {
        const resp = await fetch('/api/config/batch_env');
        const body = await resp.json();
        const ver = (body && body.data && body.data.software_version) || '';
        if (ver) {
          this.batchAi.softwareVersion = ver;
          if (this.aiDirect && !this.aiDirect.softwareVersion) this.aiDirect.softwareVersion = ver;
        }
      } catch (e) { /* 读取失败不阻断页面 */ }
    },
    async batchAiSearch() {
      if (!this.batchAi.jql.trim()) { ElMessage.warning('请输入 JQL'); return false; }
      this.running.batchSearch = true;
      this.batchAi.searchMsg = ''; this.batchAi.searchError = false;
      this.batchAi.rows = []; this.batchAi.selected = []; this.batchAi.runResults = []; this.batchAi.runDoneMsg = '';
      this.batchAi.extractMsg = ''; this.batchAi.triggerTimes = {}; this.batchAi.csvTriggerTimes = {}; this.batchAi.filteredKeys = []; this.batchAi.filterMsg = ''; this.batchAi.filterDeduped = false;
      try {
        const body = await api('/api/test/batch_ai_search', { method: 'POST', body: JSON.stringify({ jql: this.batchAi.jql }) });
        this.batchAi.rows = body.data.rows;
        this.batchAi.searchMsg = body.message;
        return true;
      } catch (e) { this.batchAi.searchMsg = e.message || '搜索失败'; this.batchAi.searchError = true; return false; } finally { this.running.batchSearch = false; }
    },
    onFilterAllChange(val) { if (val) { this.batchAi.filterPcOnly = false; this.batchAi.filterOnlineOnly = false; } },
    onFilterSourceChange() { if (this.batchAi.filterPcOnly || this.batchAi.filterOnlineOnly) { this.batchAi.filterAllExisting = false; } },
    async batchAiFilter() {
      if (!this.batchAi.rows.length) return ElMessage.warning('请先执行步骤1');
      this.running.batchFilter = true; this.batchAi.filterMsg = ''; this.batchAi.filterError = false;
      this.batchAi.filterCounts = null; this.batchAi.filteredKeys = [];
      try {
        const keys = this.batchAi.rows.map(r => r.key);
        const body = await api('/api/test/batch_ai_filter', { method: 'POST', body: JSON.stringify({
          keys, filter_all: this.batchAi.filterAllExisting, filter_pc_only: this.batchAi.filterPcOnly,
          filter_online_only: this.batchAi.filterOnlineOnly, filter_ai_preliminary: this.batchAi.filterAiPreliminary,
          filter_existing_success: this.batchAi.filterExistingSuccess
        }) });
        this.batchAi.filteredKeys = body.data.filtered || [];
        this.batchAi.filterMsg = body.message;
        this.batchAi.filterCounts = body.data.counts || null; this.batchAi.filterDeduped = true;
      } catch (e) { this.batchAi.filterMsg = e.message || '过滤失败'; this.batchAi.filterError = true; } finally { this.running.batchFilter = false; }
    },
    async batchAiSample(silent = false) {
      if (!this.batchAi.filteredKeys.length && !this.batchAi.rows.length) {
        if (!silent) ElMessage.warning('请先执行步骤1和步骤3');
        return null;
      }
      if (!silent) {
        this.running.batchSample = true;
        this.batchAi.sampleMsg = ''; this.batchAi.sampleError = false;
        this.batchAi.selected = []; this.batchAi.runResults = []; this.batchAi.runDoneMsg = ''; this.batchAi.sampleStats = null;
      }
      const sampleAbort = AbortSignal.timeout(600000);
      try {
        const keys = this.batchAi.filteredKeys.length ? this.batchAi.filteredKeys : this.batchAi.rows.map(r => r.key);
        const body = await api('/api/test/batch_ai_sample', { method: 'POST', body: JSON.stringify({ keys, count: this.batchAi.sampleCount, csv_trigger_times: this.batchAi.csvTriggerTimes, reset_stop: !silent, prefiltered: !silent && this.batchAi.filterDeduped }), signal: sampleAbort });
        const result = { selected: body.data.selected, trigger_times: body.data.trigger_times || {},
          sampleStats: { selected: body.data.selected_count || 0, cloud_picked: body.data.cloud_picked || 0, csv_hit: body.data.csv_hit || 0, new_extracted: body.data.new_extracted || 0, extract_failed: body.data.extract_failed || 0 },
          message: body.message };
        if (!silent) { this.batchAi.selected = result.selected; this.batchAi.triggerTimes = result.trigger_times; this.batchAi.sampleStats = result.sampleStats; this.batchAi.sampleMsg = result.message; }
        return result;
      } catch (e) {
        if (!silent) { this.batchAi.sampleMsg = e.message || '抽取失败'; this.batchAi.sampleError = true; }
        return null;
      } finally { if (!silent) this.running.batchSample = false; }
    },
    async batchAiRun() {
      if (!this.batchAi.selected.length) return ElMessage.warning('请先执行步骤3');
      this.running.batchRun = true;
      this.batchAi.runResults = []; this.batchAi.runTotal = this.batchAi.selected.length; this.batchAi.runDone = 0; this.batchAi.runDoneMsg = '';
      this.batchAiAbort = new AbortController();
      try {
        const resp = await fetch('/api/test/batch_ai_run', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ bugids: this.batchAi.selected, trigger_times: this.batchAi.triggerTimes,
            analysis_concurrency: this.batchAi.analysisConcurrency, download_concurrency: this.batchAi.downloadConcurrency,
            model: this.batchAi.model, trigger_source: this.batchAi.triggerSource, software_version: this.batchAi.softwareVersion, continuous: this.batchAi.continuous,
            dynamic_queue: this.batchAi.dynamicQueue }),
          signal: this.batchAiAbort.signal,
        });
        const reader = resp.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
        while (true) {
          const { done, value } = await reader.read(); if (done) break;
          buffer += decoder.decode(value, { stream: true }); const lines = buffer.split('\n'); buffer = lines.pop() || '';
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const evt = JSON.parse(line.slice(6));
              if (evt.type === 'progress') {
                this.batchAi.runDone = evt.index;
                this.batchAi.runResults.push({ 'jira号': evt.bugid, '执行结果': evt.status === 'success' ? '成功' : '失败', '报告长度': evt.report_len || 0, '备注': evt.msg || '', '问题发生时间': evt.exec_time || '', '执行时间': evt.analysis_time || '', '开始时间': evt.start_time || '' });
              } else if (evt.type === 'done') {
                let doneMsg = `全部完成: ${evt.success}/${evt.total} 成功`;
                if (evt.skipped) doneMsg += `，已跳过 ${evt.skipped} 条`;
                doneMsg += `，已写入 ${evt.csv_path}`;
                this.batchAi.runDoneMsg = doneMsg;
              } else if (evt.type === 'error') {
                throw new Error(evt.message || '批量执行失败');
              }
            } catch (e) { /* ignore */ }
          }
        }
      } catch (e) { if (e.name === 'AbortError') ElMessage.warning('已停止'); else ElMessage.error('批量执行失败: ' + e.message); }
      finally { this.running.batchRun = false; }
    },
    async batchAiRunOnline() {
      if (!this.batchAi.selected.length) return ElMessage.warning('请先执行抽样');
      this.running.batchRun = true;
      this.batchAi.runResults = []; this.batchAi.runTotal = this.batchAi.selected.length; this.batchAi.runDone = 0; this.batchAi.runDoneMsg = '';
      this.batchAiAbort = new AbortController();
      try {
        const resp = await fetch('/api/test/prod_batch_run', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ bugids: this.batchAi.selected, trigger_times: this.batchAi.triggerTimes, skip_existing: false,
            exec_mode: this.batchAi.execMode,
            analysis_concurrency: this.batchAi.analysisConcurrency, download_concurrency: this.batchAi.downloadConcurrency,
            model: this.batchAi.model, trigger_source: this.batchAi.triggerSource, software_version: this.batchAi.softwareVersion, continuous: this.batchAi.continuous }),
          signal: this.batchAiAbort.signal,
        });
        const reader = resp.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
        while (true) {
          const { done, value } = await reader.read(); if (done) break;
          buffer += decoder.decode(value, { stream: true }); const lines = buffer.split('\n'); buffer = lines.pop() || '';
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const evt = JSON.parse(line.slice(6));
              if (evt.type === 'progress') {
                this.batchAi.runDone = evt.index;
                this.batchAi.runResults.push({ 'jira号': evt.bugid, '执行结果': evt.status === 'success' ? '成功' : '失败', '问题发生时间': evt.exec_time || '', '执行时间': evt.analysis_time || '', '开始时间': evt.start_time || '', '备注': evt.msg || '' });
              } else if (evt.type === 'done') { this.batchAi.runDoneMsg = evt.message || '线上执行完成'; }
              else if (evt.type === 'stopped') { this.batchAi.stopRequested = true; this.batchAi.runDoneMsg = evt.message || '已停止：当前提取已保存，后续队列取消'; }
              else if (evt.type === 'error') { throw new Error(evt.message || '线上执行失败'); }
            } catch (e) { /* ignore */ }
          }
        }
      } catch (e) { if (e.name === 'AbortError') ElMessage.warning('已停止'); else ElMessage.error('线上批量执行失败: ' + e.message); }
      finally { this.running.batchRun = false; }
    },

    setBatchMeta(target, mode) {
      const isSingle = target === 'aiDirect';
      const defaults = mode === 'online'
        ? { analysisConcurrency: isSingle ? 10 : 6, downloadConcurrency: 2, model: 'deepseek-v-pro', triggerSource: '线上' }
        : { analysisConcurrency: isSingle ? 20 : 10, downloadConcurrency: 4, model: 'deepseek-v-pro', triggerSource: 'PC' };
      Object.assign(this[target], defaults);
      if (isSingle) {
        // 单个执行独立使用提交并发，不复用批量页 localStorage 旧配置
        this.aiDirect.submitConcurrency = defaults.analysisConcurrency;
        return;
      }
      this.loadEnvSettings(mode, target);
    },
    saveEnvSettings() {
      const mode = this.batchAi.execMode;
      if (!mode) return;
      const data = {
        analysisConcurrency: this.batchAi.analysisConcurrency,
        downloadConcurrency: this.batchAi.downloadConcurrency,
        model: this.batchAi.model,
        triggerSource: this.batchAi.triggerSource,
        softwareVersion: this.batchAi.softwareVersion,
        waitMode: this.batchAi.waitMode,
        dynamicQueue: this.batchAi.dynamicQueue,
      };
      localStorage.setItem(`envSettings_${mode}`, JSON.stringify(data));
      // 软件版本持久化到后端配置，换浏览器/换机器也能读到
      this.persistBatchEnv();
      this.batchAi.envSavedMsg = '已保存';
      setTimeout(() => { this.batchAi.envSavedMsg = ''; }, 2000);
    },
    persistBatchEnv() {
      const ver = (this.batchAi.softwareVersion || '').trim();
      if (!ver) return;
      fetch('/api/config/batch_env', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ software_version: ver }),
      }).then(r => r.json()).then(j => {
        if (!j.ok) ElMessage.error(j.message || '保存软件版本失败');
      }).catch(() => { /* 后端不可用时不阻断执行 */ });
    },
    loadEnvSettings(mode, target = 'batchAi') {
      try {
        const raw = localStorage.getItem(`envSettings_${mode || this[target].execMode}`);
        if (!raw) return;
        const data = JSON.parse(raw);
        if (data.analysisConcurrency) this[target].analysisConcurrency = data.analysisConcurrency;
        if (data.downloadConcurrency) this[target].downloadConcurrency = data.downloadConcurrency;
        if (data.model) this[target].model = data.model;
        if (data.triggerSource) this[target].triggerSource = data.triggerSource;
        if (data.softwareVersion) this[target].softwareVersion = data.softwareVersion;
        if (data.waitMode) this[target].waitMode = data.waitMode;
        if (typeof data.dynamicQueue === 'boolean') this[target].dynamicQueue = data.dynamicQueue;
      } catch (e) { /* ignore */ }
    },
    async checkBatchDone(ids, source) {
      const body = await api('/api/test/batch_done_status', {
        method: 'POST', body: JSON.stringify({ bugids: ids, source }),
      });
      return body.data || {};
    },
    async _singleTriggerTime(key) {
      const body = await api('/api/test/batch_ai_sample', {
        method: 'POST',
        body: JSON.stringify({ keys: [key], count: 1, csv_trigger_times: this.batchAi.csvTriggerTimes, reset_stop: false, prefiltered: true }),
      });
      const d = body.data || {};
      return (d.trigger_times && d.trigger_times[key]) || '';
    },
    async runDynamicQueue() {
      const source = this.batchAi.execMode === 'online' ? 'parseFullTicket' : 'jira_analyze';
      this.batchAi.continuousRunning = true;
      let pending = Array.from(new Set(this.batchAi.filteredKeys));
      try {
        await this.batchAiSample();
        this.batchAi.selected = Array.from(new Set(this.batchAi.selected));
        this.batchAi.filteredKeys = this.batchAi.filteredKeys.filter(k => !this.batchAi.selected.includes(k));
        if (!this.batchAi.selected.length) throw new Error('动态队列抽样结果为空');
        if (this.batchAi.execMode === 'online') await this.batchAiRunOnline(); else await this.batchAiRun();
        // 过滤无问题发生时间的幽灵项：后端 prod_batch_run 会静默丢弃无问题发生时间的 bugid，
        // 如果不在此处过滤，它们会永远卡在在途列表中直到 55 分钟超时
        let inflight = this.batchAi.selected.filter(k => this.batchAi.triggerTimes[k]);
        const ghostCount = this.batchAi.selected.length - inflight.length;
        if (ghostCount) {
          this.batchAi.sampleMsg = `抽样 ${this.batchAi.selected.length} 条，${ghostCount} 条无问题发生时间已跳过`;
          this.batchAi.runTotal = inflight.length;  // 修正进度条总数
        }
        pending = pending.filter(k => !inflight.includes(k));
        const inflightSince = new Map();
        const markInflight = (k) => inflightSince.set(k, Date.now());
        inflight.forEach(markInflight);
        this.batchAi.oneClickMsg = `动态队列启动：在途 ${inflight.length}，待执行 ${pending.length}`;
        let doneTotal = 0;
        let submitFail = 0;
        let timeoutCount = 0;
        while ((inflight.length || pending.length) && !this.batchAi.stopRequested) {
          if (this.batchAiAbort && this.batchAiAbort.signal.aborted) break;
          let status = {};
          try { status = await this.checkBatchDone(inflight, source); } catch (e) { /* 下轮再查 */ }
          const done = status.done || [];
          if (done.length) {
            const doneSet = new Set(done);
            inflight = inflight.filter(k => !doneSet.has(k));
            done.forEach(k => inflightSince.delete(k));
            doneTotal += done.length;
            this.batchAi.runDone += done.length;
            // 逐条展示已完成的 Jira 详情
            const details = status.details || [];
            for (const d of details) {
              if (d['jira号']) this.batchAi.runResults.push(d);
            }
          }
          const now = Date.now();
          const timedOut = inflight.filter(k => now - (inflightSince.get(k) || now) > 55 * 60 * 1000);
          if (timedOut.length) {
            const tset = new Set(timedOut);
            inflight = inflight.filter(k => !tset.has(k));
            timedOut.forEach(k => inflightSince.delete(k));
            timeoutCount += timedOut.length;
          }
          while (inflight.length < 25 && pending.length && !this.batchAi.stopRequested) {
            const next = pending.shift();
            let tt = '';
            try { tt = await this._singleTriggerTime(next); } catch (e) { tt = ''; }
            if (!tt) { submitFail += 1; continue; }
            try {
              await api('/api/test/batch_ai_single', {
                method: 'POST',
                body: JSON.stringify({ bugid: next, trigger_time: tt, exec_mode: this.batchAi.execMode }),
              });
              inflight.push(next);
              markInflight(next);
              this.batchAi.filteredKeys = this.batchAi.filteredKeys.filter(k => k !== next);
            } catch (e) { submitFail += 1; }
          }
          this.batchAi.oneClickMsg = `动态队列：在途 ${inflight.length} | 已完成 ${doneTotal} | 待执行 ${pending.length}${submitFail ? ` | 提交失败 ${submitFail}` : ''}${timeoutCount ? ` | 超时 ${timeoutCount}` : ''}`;
          await new Promise(r => setTimeout(r, 30000));
        }
        this.batchAi.oneClickMsg = this.batchAi.stopRequested
          ? `动态队列已停止：已完成 ${doneTotal}，在途 ${inflight.length}，待执行 ${pending.length}`
          : `动态队列完成：共完成 ${doneTotal} 条`;
      } finally { this.batchAi.continuousRunning = false; }
    },
    async batchAiOneClick() {
      this.running.batchOneClick = true;
      this.batchAi.oneClickMsg = ''; this.batchAi.oneClickError = false; this.batchAi.continuousRunning = false;
      this.batchAi.stopRequested = false;
      this.batchAiAbort = new AbortController();
      try {
        if (!this.batchAi.softwareVersion.trim()) throw new Error('请填写软件版本');
        this.persistBatchEnv();   // 执行时顺带写回配置，下次打开自动带出
        if (!this.batchAi.jql.trim()) throw new Error('请输入 JQL');
        const searchOk = await this.batchAiSearch();
        if (!searchOk) throw new Error(`搜索失败: ${this.batchAi.searchMsg || '未知错误'}`);
        if (!this.batchAi.rows.length) throw new Error('候选列表为空（JQL 未匹配到任何 VCU 缺陷）');
        const hasAnyFilter = this.batchAi.filterAllExisting || this.batchAi.filterPcOnly || this.batchAi.filterOnlineOnly || this.batchAi.filterAiPreliminary || this.batchAi.filterExistingSuccess;
        if (hasAnyFilter) {
          await this.batchAiFilter(false);
          if (!this.batchAi.filteredKeys.length) {
            const modeLabel = this.batchAi.execMode === 'online' ? '线上' : 'PC';
            this.batchAi.oneClickMsg = `${modeLabel}一键执行: 所有候选均已执行完毕，无剩余内容`;
            this.batchAi.oneClickError = false;
            return;
          }
        }
        else { this.batchAi.filteredKeys = this.batchAi.rows.map(r => r.key); }
        if (this.batchAi.dynamicQueue) {
          await this.runDynamicQueue();
          return;
        }
        const runOneRound = async (roundLabel = '') => {
          await this.batchAiSample();
          if (this.batchAi.stopRequested) { const e = new Error('stopped'); e.name = 'AbortError'; throw e; }
          if (!this.batchAi.selected.length) throw new Error(`${roundLabel}抽样结果为空`);
          const _attempted = new Set(this.batchAi.selected);
          if (this.batchAi.execMode === 'online') { await this.batchAiRunOnline(); } else { await this.batchAiRun(); }
          this.batchAi.filteredKeys = this.batchAi.filteredKeys.filter(k => !_attempted.has(k));
        };
        // 执行后从候选池中移除已执行的 Jira，缩小池子
        const shrinkPool = () => {
          const executed = new Set(this.batchAi.runResults.map(r => r['jira号']).filter(Boolean));
          if (executed.size) {
            this.batchAi.filteredKeys = this.batchAi.filteredKeys.filter(k => !executed.has(k));
          }
        };
        if (!this.batchAi.continuous) {
          await runOneRound();
          const modeLabel = this.batchAi.execMode === 'online' ? '线上' : 'PC';
          this.batchAi.oneClickMsg = `${modeLabel}一键执行完成: ${this.batchAi.runDone}/${this.batchAi.runTotal} 成功`;
        } else {
          this.batchAi.continuousRunning = true;
          const totalRounds = this.batchAi.rounds;
          const intervalMs = this.batchAi.interval * 60 * 1000;
          this.batchAi.currentRound = 1;
          try { await runOneRound('[1/' + totalRounds + '] '); shrinkPool(); }
          catch (e) {
            if (e.name === 'AbortError') { this.batchAi.oneClickMsg = `持续执行已停止（完成 0/${totalRounds} 轮）`; this.batchAi.oneClickError = false; }
            else { this.batchAi.oneClickMsg = `[1/${totalRounds}] 执行中断: ${e.message}`; this.batchAi.oneClickError = true; }
            this.batchAi.continuousRunning = false; return;
          }
          if (this.batchAi.stopRequested) { this.batchAi.oneClickMsg = '持续执行已停止：当前提取已保存，后续队列取消'; this.batchAi.oneClickError = false; this.batchAi.continuousRunning = false; return; }
          for (let i = 2; i <= totalRounds; i++) {
            if (this.batchAi.stopRequested || (this.batchAiAbort && this.batchAiAbort.signal.aborted)) { this.batchAi.oneClickMsg = `持续执行已停止（完成 ${i - 2}/${totalRounds} 轮）`; this.batchAi.oneClickError = false; break; }
            this.batchAi.preSample = { ready: false, selected: [], trigger_times: {}, sampleStats: null, error: null };
            const prevBatchIds = [...this.batchAi.selected];
            const prevSource = this.batchAi.execMode === 'online' ? 'parseFullTicket' : 'jira_analyze';
            const remaining = this.batchAi.filteredKeys.length;
            this.batchAi.oneClickMsg = `第 ${i - 1} 轮完成 | 剩余 ${remaining} 个候选 | 正在预提取第 ${i}/${totalRounds} 轮问题发生时间...`;
            const preSamplePromise = this.batchAiSample(true).then(result => {
              if (result) { this.batchAi.preSample = { ready: true, selected: result.selected, trigger_times: result.trigger_times, sampleStats: result.sampleStats, error: null }; }
              else { this.batchAi.preSample = { ready: false, selected: [], trigger_times: {}, sampleStats: null, error: '预提取失败' }; }
            });
            const waitUntil = Date.now() + intervalMs;
            const waitMode = this.batchAi.waitMode || 'fixed';
            let aborted = false;
            let doneCount = 0;
            let lastDoneCheck = 0;
            while (Date.now() < waitUntil) {
              if (this.batchAi.stopRequested || (this.batchAiAbort && this.batchAiAbort.signal.aborted)) { aborted = true; break; }
              if (waitMode === 'dynamic' && prevBatchIds.length && Date.now() - lastDoneCheck >= 10000) {
                lastDoneCheck = Date.now();
                try {
                  const st = await this.checkBatchDone(prevBatchIds, prevSource);
                  doneCount = st.done_count || 0;
                  if (st.all_done) break;
                } catch (e) { /* 查询失败继续等到最长等待 */ }
              }
              const remainSec = Math.ceil((waitUntil - Date.now()) / 1000);
              const mm = Math.floor(remainSec / 60); const ss = remainSec % 60;
              const preStatus = this.batchAi.preSample.ready ? '✅ 就绪' : (this.batchAi.preSample.error ? '❌ 失败' : '⏳ 提取中');
              const waitLabel = waitMode === 'dynamic'
                ? `动态等待：上一批已写入 ${doneCount}/${prevBatchIds.length}，最长剩余`
                : '等待间隔';
              this.batchAi.oneClickMsg = `${waitLabel}（${mm}:${String(ss).padStart(2, '0')}）| 剩余 ${remaining} 个候选 | 第 ${i} 轮预提取: ${preStatus}`;
              await new Promise(r => setTimeout(r, 1000));
            }
            if (aborted) { this.batchAi.oneClickMsg = `持续执行已停止（完成 ${i - 1}/${totalRounds} 轮）`; this.batchAi.oneClickError = false; break; }
            await preSamplePromise;
            if (this.batchAi.stopRequested) { this.batchAi.oneClickMsg = '持续执行已停止：当前提取已保存，后续队列取消'; this.batchAi.oneClickError = false; break; }
            this.batchAi.currentRound = i;
            if (this.batchAi.preSample.error) { this.batchAi.oneClickMsg = `[${i}/${totalRounds}] 预提取失败，停止执行`; this.batchAi.oneClickError = false; break; }
            if (!this.batchAi.preSample.selected.length) { this.batchAi.oneClickMsg = `持续执行完成：已完成 ${i - 1}/${totalRounds} 轮，无剩余可执行候选`; this.batchAi.oneClickError = false; break; }
            this.batchAi.selected = this.batchAi.preSample.selected;
            this.batchAi.triggerTimes = this.batchAi.preSample.trigger_times;
            this.batchAi.sampleStats = this.batchAi.preSample.sampleStats;
            this.batchAi.preSample = null;
            try {
              if (this.batchAi.execMode === 'online') { await this.batchAiRunOnline(); } else { await this.batchAiRun(); }
              shrinkPool();
              if (this.batchAi.stopRequested) { this.batchAi.oneClickMsg = '持续执行已停止：当前提取已保存，后续队列取消'; this.batchAi.oneClickError = false; break; }
              // 候选池不足时提前结束，避免下一轮空转
              if (this.batchAi.filteredKeys.length < this.batchAi.sampleCount && i < totalRounds) {
                this.batchAi.oneClickMsg = `持续执行完成：已完成 ${i}/${totalRounds} 轮，剩余 ${this.batchAi.filteredKeys.length} 个候选不足一轮`;
                this.batchAi.oneClickError = false; break;
              }
            } catch (e) {
              if (e.name === 'AbortError') { this.batchAi.oneClickMsg = `持续执行已停止（完成 ${i - 1}/${totalRounds} 轮）`; this.batchAi.oneClickError = false; }
              else { this.batchAi.oneClickMsg = `[${i}/${totalRounds}] 执行中断: ${e.message}`; this.batchAi.oneClickError = true; }
              break;
            }
          }
          this.batchAi.continuousRunning = false; this.batchAi.preSample = null;
          if (!this.batchAi.oneClickError && !this.batchAi.oneClickMsg.includes('已停止')) { this.batchAi.oneClickMsg = `持续执行完成：共 ${totalRounds} 轮`; }
        }
      } catch (e) { this.batchAi.oneClickMsg = '一键执行中断: ' + e.message; this.batchAi.oneClickError = true; }
      finally { this.running.batchOneClick = false; }
    },
    stopBatchOneClick() {
      if (this.batchAi.stopRequested) return;
      this.batchAi.stopRequested = true;
      this.batchAi.oneClickMsg = '正在立即停止...';
      this.batchAi.oneClickError = false;
      // 通知后端：抽样提取、线上批量、PC 批量立即停止
      fetch('/api/test/batch_ai_extract_times/stop', { method: 'POST' }).catch(() => {});
      fetch('/api/test/batch_ai_run/stop', { method: 'POST' }).catch(() => {});
      fetch('/api/test/prod_batch_run/stop', { method: 'POST' }).catch(() => {});
      // PC 模式执行阶段没有服务端提取队列，直接中止当前分析请求；线上模式等后端优雅返回
      if (this.batchAi.execMode !== 'online' && this.batchAiAbort) this.batchAiAbort.abort();
    },
    parseAiDirectBugids() {
      const ids = this.aiDirect.bugidsRaw.split(/[\s,，;；]+/).map(s => s.trim()).filter(Boolean);
      this.aiDirect.parsed = [...new Set(ids)];
      this.aiDirect.timeRows = []; this.aiDirect.triggerTimes = {}; this.aiDirect.filterInfo = '';
    },
    async applyAiDirectFilter() {
      if (!this.aiDirect.parsed.length) return;
      this.aiDirect.filterLoading = true; this.aiDirect.filterInfo = '';
      try {
        const before = this.aiDirect.parsed.length;
        const exclude = new Set();
        let pcRemoved = 0, aiRemoved = 0;
        if (this.aiDirect.filterPcSuccess) {
          const body = await api('/api/test/filter_success_jiras', { method: 'POST', body: JSON.stringify({ bugids: this.aiDirect.parsed }) });
          const pcSet = new Set((body.data || {}).pc_success || []);
          pcSet.forEach(k => exclude.add(k));
          pcRemoved = pcSet.size;
        }
        if (this.aiDirect.filterAiPreliminary) {
          const body = await api('/api/test/filter_ai_preliminary_jiras', { method: 'POST', body: JSON.stringify({ bugids: this.aiDirect.parsed }) });
          const aiSet = new Set((body.data || {}).ai_preliminary || []);
          aiSet.forEach(k => exclude.add(k));
          aiRemoved = aiSet.size;
        }
        this.aiDirect.parsed = this.aiDirect.parsed.filter(k => !exclude.has(k));
        for (const k of exclude) delete this.aiDirect.triggerTimes[k];
        this.aiDirect.filterInfo = `过滤前 ${before} 条，PC 排除 ${pcRemoved} 条，AI初步分析排除 ${aiRemoved} 条，剩余 ${this.aiDirect.parsed.length} 条`;
      } catch (e) { ElMessage.error('过滤失败: ' + (e.message || '')); } finally { this.aiDirect.filterLoading = false; }
    },
    async queryVcsProblemTime() {
      if (!this.aiDirect.parsed.length) return ElMessage.warning('请先输入 Jira 号');
      this.aiDirect.problemTimeLoading = true;
      try {
        const res = await api('/api/test/vcs_problem_time_query', {
          method: 'POST', body: JSON.stringify({ bugids: this.aiDirect.parsed }),
        });
        const data = res.data || {};
        this.aiDirect.problemTimes = data.problem_times || {};
        this.aiDirect.problemTimeHit = data.hit || 0;
        // 查询后同步展示明细表（包含命中与未命中的 Jira）
        this.aiDirect.timeRows = this.aiDirect.parsed.map((k: string) => ({
          'jira号': k,
          '问题发生时间': this.aiDirect.problemTimes[k] || '',
          '来源': this.aiDirect.problemTimes[k] ? '问题发生时间' : '无',
        }));
        ElMessage.success(res.message || `查询到 ${this.aiDirect.problemTimeHit} 条有问题发生时间`);
      } catch (e) { ElMessage.error('查询问题发生时间失败: ' + (e.message || '')); }
      finally { this.aiDirect.problemTimeLoading = false; }
    },
    async _extractTimesSSE(keys) {
      const resp = await fetch('/api/test/batch_ai_extract_times', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ keys }) });
      const reader = resp.body.getReader(); const decoder = new TextDecoder(); let buffer = '', result = {};
      while (true) {
        const { done, value } = await reader.read(); if (done) break;
        buffer += decoder.decode(value, { stream: true }); const lines = buffer.split('\n'); buffer = lines.pop() || '';
        for (const line of lines) { if (!line.startsWith('data: ')) continue; try { const evt = JSON.parse(line.slice(6)); if (evt.type === 'done') result = evt; } catch (e) { /* ignore */ } }
      }
      return result;
    },
    async runAiDirectExtract() {
      if (!this.aiDirect.parsed.length) { this.parseAiDirectBugids(); }
      if (!this.aiDirect.parsed.length) return ElMessage.warning('请先输入 Jira 号');
      this.running.aiDirectExtract = true;
      try {
        const evt = await this._extractTimesSSE(this.aiDirect.parsed);
        const times = evt.trigger_times || {}; const sources = evt.sources || {};
        this.aiDirect.triggerTimes = times;
        this.aiDirect.timeRows = this.aiDirect.parsed.map(k => ({ 'jira号': k, '问题发生时间': times[k] || '', '来源': sources[k] || '' }));
        ElMessage.success(`提取完成: ${Object.keys(times).length}/${this.aiDirect.parsed.length} 有问题发生时间`);
      } catch (e) { ElMessage.error('提取问题发生时间失败: ' + (e.message || '')); } finally { this.running.aiDirectExtract = false; }
    },
    async runAiDirectAnalyze() {
      if (!this.aiDirect.parsed.length) { this.parseAiDirectBugids(); }
      if (!this.aiDirect.parsed.length) return ElMessage.warning('请先输入 Jira 号');
      if (!Object.keys(this.aiDirect.triggerTimes).length) { await this.runAiDirectExtract(); }
      this.running.aiDirectRun = true; this.aiDirect.runResults = []; this.aiDirect.runTotal = this.aiDirect.parsed.length; this.aiDirect.runDone = 0; this.aiDirect.runDoneMsg = '';
      this.aiDirectAbort = new AbortController();
      try {
        const resp = await fetch('/api/test/batch_ai_run', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ bugids: this.aiDirect.parsed, trigger_times: this.aiDirect.triggerTimes,
            analysis_concurrency: this.aiDirect.submitConcurrency, submit_concurrency: this.aiDirect.submitConcurrency,
            download_concurrency: this.aiDirect.downloadConcurrency,
            model: this.aiDirect.model, trigger_source: this.aiDirect.triggerSource }),
          signal: this.aiDirectAbort.signal,
        });
        const reader = resp.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
        while (true) {
          const { done, value } = await reader.read(); if (done) break;
          buffer += decoder.decode(value, { stream: true }); const lines = buffer.split('\n'); buffer = lines.pop() || '';
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const evt = JSON.parse(line.slice(6));
              if (evt.type === 'progress') {
                this.aiDirect.runDone = evt.index;
                this.aiDirect.runResults.push({ 'jira号': evt.bugid, '执行结果': evt.status === 'success' ? '成功' : '失败', '备注': evt.msg || '', '问题发生时间': evt.exec_time || '', '执行时间': evt.analysis_time || '' });
              } else if (evt.type === 'done') {
                let doneMsg = `执行完成: ${evt.success}/${evt.total} 成功`;
                if (evt.csv_path) doneMsg += `，已写入 ${evt.csv_path}`;
                this.aiDirect.runDoneMsg = doneMsg;
              }
            } catch (e) { /* ignore */ }
          }
        }
      } catch (e) { if (e.name === 'AbortError') ElMessage.warning('已停止'); else ElMessage.error('触发分析失败: ' + e.message); }
      finally { this.running.aiDirectRun = false; }
    },
    async runAiDirectOneClick() {
      const now = Date.now();
      if (this.aiDirect._lastClickTime && (now - this.aiDirect._lastClickTime) < 60000) {
        const remain = Math.ceil((60000 - (now - this.aiDirect._lastClickTime)) / 1000);
        return ElMessage.warning(`请勿重复点击，${remain}秒后可再次执行`);
      }
      this.aiDirect._lastClickTime = now;
      if (!this.aiDirect.parsed.length) { this.parseAiDirectBugids(); }
      if (!this.aiDirect.parsed.length) return ElMessage.warning('请先输入 Jira 号');
      if (!this.aiDirect.execMode) return ElMessage.warning('请选择执行模式');
      // 点执行时再应用已勾选的过滤条件（不在勾选瞬间改列表）
      if (this.aiDirect.filterPcSuccess || this.aiDirect.filterAiPreliminary) {
        await this.applyAiDirectFilter();
        if (!this.aiDirect.parsed.length) return ElMessage.warning('过滤后没有剩余 Jira');
      }
      // 查询问题发生时间：勾选后查询并仅执行有时间的 Jira
      if (this.aiDirect.filterProblemTime) {
        if (!Object.keys(this.aiDirect.problemTimes).length) {
          await this.queryVcsProblemTime();
        }
        const ptKeys = Object.keys(this.aiDirect.problemTimes);
        if (!ptKeys.length) return ElMessage.warning('没有查询到问题发生时间，无法执行');
        this.aiDirect.triggerTimes = { ...this.aiDirect.problemTimes };
        this.aiDirect.parsed = ptKeys;
        this.aiDirect.timeRows = ptKeys.map(k => ({ 'jira号': k, '问题发生时间': this.aiDirect.problemTimes[k], '来源': '问题发生时间' }));
      } else {
        try { await this.runAiDirectExtract(); } catch (e) { return ElMessage.error('获取问题发生时间失败: ' + (e.message || '')); }
      }
      this.running.aiDirectRun = true; this.aiDirect.runResults = []; this.aiDirect.runTotal = this.aiDirect.parsed.length; this.aiDirect.runDone = 0; this.aiDirect.runDoneMsg = '';
      this.aiDirectAbort = new AbortController();
      try {
        const isOnline = this.aiDirect.execMode === 'online';
        const url = isOnline ? '/api/test/prod_batch_run' : '/api/test/batch_ai_run';
        const body = { bugids: this.aiDirect.parsed, trigger_times: this.aiDirect.triggerTimes,
          analysis_concurrency: this.aiDirect.submitConcurrency, submit_concurrency: this.aiDirect.submitConcurrency,
          download_concurrency: this.aiDirect.downloadConcurrency,
          model: this.aiDirect.model, trigger_source: this.aiDirect.triggerSource, skip_cloud_dedup: true };
        if (isOnline) body.skip_existing = false;
        const resp = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: this.aiDirectAbort.signal });
        const reader = resp.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
        while (true) {
          const { done, value } = await reader.read(); if (done) break;
          buffer += decoder.decode(value, { stream: true }); const lines = buffer.split('\n'); buffer = lines.pop() || '';
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const evt = JSON.parse(line.slice(6));
              if (evt.type === 'progress') {
                this.aiDirect.runDone = evt.index;
                this.aiDirect.runResults.push({ 'jira号': evt.bugid || evt['Jira号'] || '', '执行结果': evt.status === 'success' ? '成功' : '失败', '备注': evt.msg || '', '问题发生时间': evt.exec_time || '', '执行时间': evt.analysis_time || '' });
              } else if (evt.type === 'done') {
                this.aiDirect.runDoneMsg = evt.message || `完成: ${this.aiDirect.runDone}/${this.aiDirect.runTotal}`;
                if (evt.interrupted) this.aiDirect.runDoneMsg += '（已中断）';
              }
            } catch (e) { /* ignore */ }
          }
        }
      } catch (e) { if (e.name === 'AbortError') ElMessage.warning('已停止'); else ElMessage.error('执行失败: ' + e.message); }
      finally { this.running.aiDirectRun = false; }
    },
    stopAiDirectAnalyze() { if (this.aiDirectAbort) this.aiDirectAbort.abort(); },
    // ========== 表单执行方法 ==========
    onFormFileChange(file) {
      this.formExec.rawFile = file.raw;
      this.formExec.fileName = file.name;
      this.formExec.uploadMsg = ''; this.formExec.uploadError = false;
      this.formExec.keys = []; this.formExec.csvTriggerTimes = {}; this.formExec.csvTimeCount = 0;
    },
    async uploadFormFile() {
      if (!this.formExec.rawFile) return ElMessage.warning('请先选择文件');
      this.formExec.uploading = true; this.formExec.uploadMsg = ''; this.formExec.uploadError = false;
      this.formExec.keys = []; this.formExec.csvTriggerTimes = {}; this.formExec.csvTimeCount = 0;
      try {
        const formData = new FormData();
        formData.append('file', this.formExec.rawFile);
        const resp = await fetch('/api/test/form_upload', { method: 'POST', body: formData });
        const body = await resp.json();
        if (!body.ok) throw new Error(body.message || '解析失败');
        this.formExec.keys = body.data.keys || [];
        this.formExec.csvTriggerTimes = body.data.csv_trigger_times || {};
        this.formExec.csvTimeCount = Object.keys(this.formExec.csvTriggerTimes).length;
        this.formExec.totalKeys = this.formExec.keys.length;
        this.formExec.uploadMsg = body.message || `解析完成: ${this.formExec.keys.length} 个 Jira 号`;
      } catch (e) {
        this.formExec.uploadMsg = '解析失败: ' + (e.message || '未知错误');
        this.formExec.uploadError = true;
      } finally { this.formExec.uploading = false; }
    },
    async startFormExec() {
      if (!this.formExec.keys.length) return ElMessage.warning('请先上传并解析文件');
      if (!this.formExec.execMode) return ElMessage.warning('请选择执行模式');
      this.formExec.running = true; this.formExec.doneMsg = ''; this.formExec.doneError = false;
      this.formExec.results = []; this.formExec.noTimeJiras = []; this.formExec.sampleStats = null;
      this.formExec.currentRound = 0;
      this.formExec.abortController = new AbortController();
      try {
        const resp = await fetch('/api/test/form_exec', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            keys: this.formExec.keys, csv_trigger_times: this.formExec.csvTriggerTimes,
            sample_count: this.formExec.sampleCount, interval_min: this.formExec.continuous ? this.formExec.interval : 0,
            total_rounds: this.formExec.continuous ? this.formExec.rounds : 1,
            exec_mode: this.formExec.execMode,
            analysis_concurrency: this.formExec.analysisConcurrency, download_concurrency: this.formExec.downloadConcurrency,
            model: this.formExec.model, trigger_source: this.formExec.triggerSource,
          }),
          signal: this.formExec.abortController.signal,
        });
        const reader = resp.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
        while (true) {
          const { done, value } = await reader.read(); if (done) break;
          buffer += decoder.decode(value, { stream: true }); const lines = buffer.split('\n'); buffer = lines.pop() || '';
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            try {
              const evt = JSON.parse(line.slice(6));
              if (evt.type === 'cache') {
                this.formExec.sampleStats = { cloud: evt.cached, pending: evt.pending };
              } else if (evt.type === 'round') {
                this.formExec.currentRound = evt.round;
              } else if (evt.type === 'sample') {
                this.formExec.sampleStats = { cloud: evt.cloud, extracted: evt.extracted, failed: evt.failed, selected: evt.selected };
              } else if (evt.type === 'progress') {
                this.formExec.results.push({
                  'jira号': evt.bugid, '执行结果': evt.status === 'success' ? '成功' : (evt.status === 'fail' ? '失败' : evt.status),
                  '问题发生时间': '', '执行时间': '', '备注': evt.msg || '',
                });
              } else if (evt.type === 'no_time') {
                this.formExec.noTimeJiras = evt.jiras || [];
              } else if (evt.type === 'waiting') {
                this.formExec.doneMsg = `第 ${evt.round} 轮完成，等待 ${evt.interval_min} 分钟后开始下一轮...`;
              } else if (evt.type === 'done') {
                let msg = `全部完成: ${evt.success}/${evt.total} 成功`;
                if (evt.no_time_count) msg += `，${evt.no_time_count} 个无问题发生时间`;
                if (evt.cloud_url) msg += `，已上传云端`;
                this.formExec.doneMsg = msg;
              } else if (evt.type === 'stopped') {
                this.formExec.doneMsg = `已停止: ${evt.success}/${evt.total} 成功`;
              } else if (evt.type === 'error') {
                this.formExec.doneMsg = evt.message || '执行出错';
                this.formExec.doneError = true;
              }
            } catch (e) { /* ignore */ }
          }
        }
      } catch (e) {
        if (e.name === 'AbortError') { this.formExec.doneMsg = '已停止'; }
        else { this.formExec.doneMsg = '执行失败: ' + e.message; this.formExec.doneError = true; }
      } finally { this.formExec.running = false; }
    },
    stopFormExec() {
      this.formExec.doneMsg = '正在停止：等待当前正在提取的 Jira 完成并写入云端，后续队列取消...';
      this.formExec.doneError = false;
      fetch('/api/test/form_exec/stop', { method: 'POST' }).catch(() => {});
    }
  },
};
</script>

<style scoped>
.batch-tabs { border-radius: 8px; }
.batch-tabs :deep(.el-tabs__content) { padding: 16px; overflow: visible; }
.exec-section { margin-bottom: 14px; padding: 12px 14px; background: #f8f9fb; border-radius: 8px; }
.section-label { font-size: 12px; font-weight: 600; color: #606266; margin-bottom: 8px; letter-spacing: 0.5px; }
.input-row { margin-bottom: 8px; }
.preset-bar { display: flex; gap: 6px; flex-wrap: wrap; }
.filter-bar { margin-top: 10px; padding: 10px 14px; background: #fafbfc; border-radius: 6px; border: 1px solid #ebeef5; }
.filter-summary { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; padding: 8px 12px; background: #f7f9fc; border-radius: 8px; }
.filter-summary .section-label { margin-right: 4px; }
.fs-sep { color: #c0c4cc; }
.fs-msg { font-size: 12px; color: #909399; margin-left: 6px; }
.filter-row { display: flex; gap: 14px; flex-wrap: wrap; align-items: center; }
.action-bar { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; padding: 10px 14px; background: #f8f9fb; border-radius: 8px; }
.action-left { display: flex; align-items: center; gap: 10px; }
.action-right { display: flex; align-items: center; gap: 8px; }
.field-hint { font-size: 12px; color: #909399; }
.params-grid { display: flex; gap: 16px; flex-wrap: wrap; align-items: center; }
.param-item { display: flex; align-items: center; gap: 6px; }
.param-label { font-size: 12px; color: #606266; }
.required-label::before { content: '*'; color: #f56c6c; margin-right: 2px; }
:deep(.is-error .el-input__wrapper) { box-shadow: 0 0 0 1px #f56c6c inset !important; }
.param-hint { font-size: 11px; color: #909399; }
.continuous-bar { display: flex; align-items: center; gap: 8px; margin-top: 10px; padding: 10px 14px; background: #f8f9fb; border-radius: 8px; flex-wrap: wrap; }
.continuous-row { display: flex; align-items: center; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
.progress-card { margin-top: 10px; padding: 10px; background: #f5f7fa; border-radius: 6px; }
.stats-row { display: flex; gap: 8px; flex-wrap: wrap; }
.selected-tags { margin-top: 6px; display: flex; gap: 4px; flex-wrap: wrap; }
.selected-tags .el-tag { margin: 0; }
.time-hint { margin-left: 3px; font-size: 10px; }
.round-info { margin-top: 8px; }
.execute-bar { display: flex; justify-content: center; align-items: center; gap: 12px; margin-top: 16px; padding-top: 14px; border-top: 1px solid #ebeef5; }
.env-settings { margin-top: 12px; padding: 10px 14px; background: #f8f9fb; border-radius: 8px; }
.env-settings .section-label { margin-bottom: 10px; }
.env-save-bar { display: flex; align-items: center; gap: 8px; margin-top: 10px; padding-top: 8px; border-top: 1px dashed #dcdfe6; }
</style>
