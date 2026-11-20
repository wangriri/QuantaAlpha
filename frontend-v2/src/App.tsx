import React, { useState, useEffect } from 'react';
import { HomePage } from '@/pages/HomePage';
import { MiningDashboardPage } from '@/pages/MiningDashboardPage';
import { FactorLibraryPage } from '@/pages/FactorLibraryPage';
import { BacktestPage } from '@/pages/BacktestPage';
import { TacticalFactorPage } from '@/pages/TacticalFactorPage';
import { SettingsPage } from '@/pages/SettingsPage';
import { TraceViewerPage } from '@/pages/TraceViewerPage';
import { PromptManagerPage } from '@/pages/PromptManagerPage';
import { Layout } from '@/components/layout/Layout';
import type { PageId } from '@/components/layout/Layout';
import { ParticleBackground } from '@/components/ParticleBackground';
import { TaskProvider, useTaskContext } from '@/context/TaskContext';

// Inner component to access context
const AppContent: React.FC = () => {
  const [currentPage, setCurrentPage] = useState<PageId>('home');
  const { miningTask } = useTaskContext();

  // Auto-switch to the dashboard for a running task or a stopped task that can resume.
  useEffect(() => {
    const shouldShowTask =
      miningTask?.status === 'running' ||
      (['cancelled', 'failed'].includes(miningTask?.status || '') && Boolean(miningTask?.sessionPath));
    if (shouldShowTask && currentPage === 'home') {
      setCurrentPage('mining_dashboard');
    }
  }, [miningTask?.taskId, miningTask?.status, miningTask?.sessionPath, currentPage]);

  return (
    <>
      <ParticleBackground />
      {/*
        Use display:none to hide non-current pages instead of conditional unmounting.
        This ensures that components are not unmounted when switching pages, so WebSocket/task state is not lost.
      */}
      <div style={{ display: currentPage === 'home' ? 'block' : 'none' }}>
        <HomePage onNavigate={setCurrentPage} />
      </div>
      <div style={{ display: currentPage === 'mining_dashboard' ? 'block' : 'none' }}>
        <MiningDashboardPage onNavigate={setCurrentPage} />
      </div>
      <div style={{ display: currentPage === 'library' ? 'block' : 'none' }}>
        <Layout currentPage={currentPage} onNavigate={setCurrentPage}>
          <FactorLibraryPage />
        </Layout>
      </div>
      <div style={{ display: currentPage === 'backtest' ? 'block' : 'none' }}>
        <Layout currentPage={currentPage} onNavigate={setCurrentPage}>
          <BacktestPage />
        </Layout>
      </div>
      <div style={{ display: currentPage === 'tactical' ? 'block' : 'none' }}>
        <Layout currentPage={currentPage} onNavigate={setCurrentPage}>
          <TacticalFactorPage />
        </Layout>
      </div>
      <div style={{ display: currentPage === 'trace' ? 'block' : 'none' }}>
        <Layout currentPage={currentPage} onNavigate={setCurrentPage}>
          <TraceViewerPage activeRunId={miningTask?.traceRunId || miningTask?.config?.traceRunId} />
        </Layout>
      </div>
      <div style={{ display: currentPage === 'prompts' ? 'block' : 'none' }}>
        <Layout currentPage={currentPage} onNavigate={setCurrentPage}>
          <PromptManagerPage />
        </Layout>
      </div>
      <div style={{ display: currentPage === 'settings' ? 'block' : 'none' }}>
        <Layout currentPage={currentPage} onNavigate={setCurrentPage}>
          <SettingsPage />
        </Layout>
      </div>
    </>
  );
};

export const App: React.FC = () => {
  return (
    <TaskProvider>
      <AppContent />
    </TaskProvider>
  );
};
