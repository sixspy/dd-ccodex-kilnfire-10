import { api } from "../api.js";
const { ref, onMounted, defineComponent } = Vue;

export function createCurveSeal() {
  return defineComponent({
    name: "CurveSeal",
    setup() {
      const firingId = ref(2);
      const data = ref({ points: [], seal: null, shadow_edits: [] });
      const reconcile = ref(null);
      const search = ref({ total: 0, hits: [] });
      const point = ref({ minute_offset: 0, temp_c: 25, use_stub: false });
      const draftNo = ref("");
      const msg = ref("");
      async function load() {
        data.value = await api(`/api/curves/${firingId.value}`);
        try {
          reconcile.value = await api(`/api/curves/${firingId.value}/reconcile`);
        } catch (e) { reconcile.value = null; }
      }
      async function runSearch() {
        const run = data.value.firing ? data.value.firing.run_no : "";
        search.value = await api(`/api/curves/draft-search?run_no=${encodeURIComponent(run)}`);
      }
      async function addPoint() {
        try {
          await api(`/api/curves/${firingId.value}/points`, { method: "POST", body: point.value });
          await load();
        } catch (e) { msg.value = e.message; }
      }
      async function addDraft() {
        try {
          await api(`/api/curves/${firingId.value}/drafts`, {
            method: "POST",
            body: { draft_no: draftNo.value || `D-${firingId.value}-${Date.now()}` },
          });
          draftNo.value = "";
          await load();
          await runSearch();
        } catch (e) { msg.value = e.message; }
      }
      async function acquire() {
        await api("/api/locks/acquire", { method: "POST", body: { lock_key: "curve-seal", ttl_seconds: 180 } });
      }
      async function promote() {
        try {
          await acquire();
          await api(`/api/firings/${firingId.value}/promote`, {
            method: "POST",
            body: { lock_key: "curve-seal" },
          });
          await load();
          await runSearch();
        } catch (e) { msg.value = e.message; }
      }
      async function shadow() {
        try {
          await api(`/api/curves/${firingId.value}/shadow-edit`, {
            method: "POST",
            body: { minute_offset: point.value.minute_offset, temp_c: point.value.temp_c },
          });
          await load();
        } catch (e) { msg.value = e.message; }
      }
      onMounted(async () => { await load(); await runSearch(); });
      return {
        firingId, data, reconcile, search, point, draftNo, msg,
        load, addPoint, addDraft, promote, shadow, runSearch,
      };
    },
    template: `
    <div class="panel">
      <h3>测温曲线封存</h3>
      <div class="row">
        <div><label>窑次ID</label><input type="number" v-model.number="firingId" @change="load(); runSearch()" /></div>
        <div><label>分钟</label><input type="number" v-model.number="point.minute_offset" /></div>
        <div><label>温度</label><input type="number" v-model.number="point.temp_c" /></div>
        <div><label>用测温桩</label><select v-model="point.use_stub"><option :value="false">否</option><option :value="true">是</option></select></div>
        <div><label>草稿号</label><input v-model="draftNo" placeholder="D-..." /></div>
        <div><label>&nbsp;</label><button class="primary" @click="addPoint">写入测温点</button></div>
        <div><label>&nbsp;</label><button class="ghost" @click="addDraft">落采集草稿</button></div>
        <div><label>&nbsp;</label><button class="ghost" @click="promote">升正封存（硬删旧稿）</button></div>
        <div><label>&nbsp;</label><button class="ghost" @click="shadow">影子改点</button></div>
      </div>
      <p class="tag-bad" v-if="msg">{{ msg }}</p>
      <p class="muted" v-if="data.seal">正式封存戳（独一枚）{{ data.seal.seal_token }} · 峰温 {{ data.seal.peak_c }}</p>
    </div>
    <div class="panel" v-if="reconcile">
      <h4>升正对账（禁叠戳·禁假绿）</h4>
      <table>
        <thead><tr><th>旧稿检索计数</th><th>正式戳数</th><th>检索归零</th><th>判定</th></tr></thead>
        <tbody>
          <tr>
            <td :class="reconcile.draft_hits === 0 ? 'tag-ok' : 'tag-bad'">{{ reconcile.draft_hits }}</td>
            <td :class="reconcile.formal_stamp_count === 1 ? 'tag-ok' : 'tag-bad'">{{ reconcile.formal_stamp_count }}</td>
            <td>{{ reconcile.search_zero ? '是' : '否' }}</td>
            <td :class="reconcile.green ? 'tag-ok' : 'tag-bad'">
              {{ reconcile.green ? '绿：归零且单正式' : '红：' + (reconcile.mirage ? '旧稿可检索/叠影假绿' : '未达正式') }}
            </td>
          </tr>
        </tbody>
      </table>
      <p class="muted">本窑次旧稿检索命中：<b :class="search.total === 0 ? 'tag-ok' : 'tag-bad'">{{ search.total }}</b>（升正后须可见归零）
        <button class="ghost" style="margin-left:8px" @click="runSearch">刷新检索</button>
      </p>
      <table v-if="search.hits.length">
        <thead><tr><th>草稿号</th><th>软删</th><th>建档时间</th></tr></thead>
        <tbody>
          <tr v-for="d in search.hits" :key="d.id">
            <td>{{ d.draft_no }}</td><td>{{ d.deleted ? '是' : '否' }}</td><td>{{ d.created_at }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <table>
        <thead><tr><th>分钟</th><th>温度</th><th>来源</th></tr></thead>
        <tbody><tr v-for="p in data.points" :key="p.id"><td>{{ p.minute_offset }}</td><td>{{ p.temp_c }}</td><td>{{ p.source }}</td></tr></tbody>
      </table>
    </div>`,
  });
}
