import React from 'react';
import { Play, Square, Workflow, XCircle } from 'lucide-react';
import { ProgressSidebar } from '@/components/ProgressSidebar';
import { LiveCharts } from '@/components/LiveCharts';
import { ChatInput } from '@/components/ChatInput';
import { FactorStatsRow } from '@/components/FactorStatsRow';
import { FactorList } from '@/components/FactorList';
import { useTaskContext } from '@/context/TaskContext';
import { Layout } from '@/components/layout/Layout';
import type { PageId } from '@/components/layout/Layout';

interface MiningDashboardPageProps {
  onNavigate?: (page: PageId) => void;
}

export const MiningDashboardPage: React.FC<MiningDashboardPageProps> = ({ onNavigate }) => {
  const {
    miningTask: task,
    miningEquityCurve: equityCurve,
    miningDrawdownCurve: drawdownCurve,
    startMining,
    stopMining,
    resumeMining,
    endMining,
  } = useTaskContext();

  // If no task, this page shouldn't be active (or show empty state)
  if (!task) {
    return (
      <Layout
        currentPage="home"
        onNavigate={onNavigate || (() => {})}
        showNavigation={!!onNavigate}
      >
        <div className="flex flex-col items-center justify-center min-h-[60vh] animate-fade-in-up">
          <p className="text-muted-foreground">当前无进行中的挖掘任务</p>
          <button 
            className="mt-4 text-primary hover:underline"
            onClick={() => onNavigate?.('home')}
          >
            返回主页
          </button>
        </div>
      </Layout>
    );
  }

  return (
    <Layout
      currentPage="home"
      onNavigate={onNavigate || (() => {})}
      showNavigation={!!onNavigate}
    >
      <div className="mb-4 flex flex-wrap justify-end gap-2">
        {task.status === 'running' && (
          <button
            onClick={stopMining}
            className="flex items-center gap-2 rounded-md border border-red-500/40 bg-red-500/10 px-4 py-2 text-sm font-medium text-red-600 transition-colors hover:bg-red-500 hover:text-white"
            title="停止当前挖掘任务"
          >
            <Square className="h-4 w-4" />
            停止任务
          </button>
        )}
        {['cancelled', 'failed'].includes(task.status) && task.sessionPath && (
          <button
            onClick={resumeMining}
            className="flex items-center gap-2 rounded-md border border-primary/40 bg-primary/10 px-4 py-2 text-sm font-medium text-primary transition-colors hover:bg-primary hover:text-primary-foreground"
            title="从已完成的流程步骤和股票检查点继续"
          >
            <Play className="h-4 w-4" />
            继续任务
          </button>
        )}
        {['cancelled', 'failed'].includes(task.status) && (
          <button
            onClick={async () => {
              if (!window.confirm('结束后这轮任务将不能再继续，但不会删除已生成的因子和运行记录。确定结束吗？')) return;
              await endMining();
              onNavigate?.('home');
            }}
            className="flex items-center gap-2 rounded-md border border-muted-foreground/30 px-4 py-2 text-sm font-medium text-muted-foreground transition-colors hover:border-red-500/50 hover:text-red-600"
            title="结束这轮任务，不再显示继续入口"
          >
            <XCircle className="h-4 w-4" />
            结束本轮
          </button>
        )}
        <button
          onClick={() => {
            const runId = task.traceRunId || task.config?.traceRunId;
            if (runId) localStorage.setItem('quantaalpha_trace_run_id', runId);
            onNavigate?.('trace');
          }}
          className="flex items-center gap-2 border border-primary/30 bg-primary/10 px-4 py-2 text-sm font-medium text-primary transition-all hover:bg-primary hover:text-primary-foreground"
          title="查看这次运行的结构化输出文件和 Agent 思考过程"
        >
          <Workflow className="h-4 w-4" />
          查看挖掘过程
        </button>
      </div>
      <div className="grid grid-cols-1 lg:grid-cols-4 gap-6">
        <div className="lg:col-span-1">
          <ProgressSidebar progress={task.progress} />
        </div>
        <div className="lg:col-span-3">
          <LiveCharts
            equityCurve={equityCurve}
            drawdownCurve={drawdownCurve}
            metrics={task.metrics || null}
            isRunning={task.status === 'running'}
            logs={task.logs}
          />
        </div>

        {/* New Rows - Full Width */}
        <div className="lg:col-span-4">
           <FactorStatsRow 
             metrics={task.metrics || null} 
             onBacktest={() => {
               // Set active library for backtest page
               if (task.config?.librarySuffix) {
                 const libName = `all_factors_library_${task.config.librarySuffix}.json`;
                 localStorage.setItem('quantaalpha_active_library', libName);
               } else {
                 localStorage.setItem('quantaalpha_active_library', 'all_factors_library.json');
               }
               onNavigate?.('backtest');
             }}
           />
        </div>
        <div className="lg:col-span-4">
           <FactorList metrics={task.metrics || null} />
        </div>
      </div>

      {/* Bottom Chat Input */}
      <ChatInput
        onSubmit={startMining}
        onStop={stopMining}
        isRunning={task?.status === 'running'}
      />
    </Layout>
  );
};
