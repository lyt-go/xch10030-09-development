import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import RestoreDashboard from '@/views/RestoreDashboard.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'
import EndorsementHandoffView from '@/views/EndorsementHandoffView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    { path: '/dashboard', name: 'dashboard', component: RestoreDashboard },
    { path: '/endorsement-handoff', name: 'endorsement-handoff', component: EndorsementHandoffView },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
