/**
 * TaskContext — Global Task State Management
 *
 * Lifts mining and backtest task state, WebSocket connection, and polling logic
 * to App level, so running state is not lost when switching pages.
 */

import React, { createContext, useContext, useState, useCallback, useRef, useEffect } from 'react';
import type {
  Task,
  TaskConfig,
  LogEntry,
  RealtimeMetrics,
  TimeSeriesData,
  WsMessage,
} from '@/types';
import { generateId } from '@/utils';
import {
  startMining as apiStartMining,
  getMiningStatus,
  cancelMining as apiCancelMining,
  resumeMining as apiResumeMining,
  endMining as apiEndMining,
  listTasks as apiListTasks,
  startEvaluation as apiStartEvaluation,
  getEvaluationStatus,
  cancelEvaluation as apiCancelEvaluation,
  connectMiningWs,
  healthCheck,
  getSystemConfig,
} from '@/services/api';
import type { EvaluationStartParams } from '@/services/api';
import { getDefaultMiningDirection } from '@/utils/miningDirections';

// ========================== Backtest local type ==========================

export interface BacktestTask {
  taskId: string;
  status: string;
  progress: {
    phase: string;
    progress: number;
    message: string;
    timestamp: string;
  };
  logs: LogEntry[];
  metrics: Record<string, any>;
  config: Record<string, any>;
  createdAt: string;
  updatedAt: string;
}

// ========================== Context Value ==========================

interface TaskContextValue {
  // Backend health
  backendAvailable: boolean | null;

  // ---- Mining ----
  miningTask: Task | null;
  miningEquityCurve: TimeSeriesData[];
  miningDrawdownCurve: TimeSeriesData[];
  miningIcTimeSeries: TimeSeriesData[];
  startMining: (config: TaskConfig) => void;
  stopMining: () => void;
  resumeMining: () => void;
  endMining: () => Promise<void>;
  resetMiningTask: () => void;

  // ---- Backtest ----
  backtestTask: BacktestTask | null;
  backtestLogs: LogEntry[];
  startBacktestTask: (params: EvaluationStartParams) => Promise<void>;
  stopBacktestTask: () => void;
}

const TaskContext = createContext<TaskContextValue | null>(null);

// ========================== Provider ==========================

export const TaskProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  // ---- Backend health ----
  const [backendAvailable, setBackendAvailable] = useState<boolean | null>(null);

  useEffect(() => {
    healthCheck()
      .then(() => setBackendAvailable(true))
      .catch(() => setBackendAvailable(false));
  }, []);

  // ==================================================================
  // MINING
  // ==================================================================
  const [miningTask, setMiningTask] = useState<Task | null>(() => {
    try {
      const saved = localStorage.getItem('quantaalpha_active_mining_task');
      return saved ? JSON.parse(saved) as Task : null;
    } catch {
      return null;
    }
  });
  const [miningEquityCurve, setMiningEquityCurve] = useState<TimeSeriesData[]>([]);
  const [miningDrawdownCurve, setMiningDrawdownCurve] = useState<TimeSeriesData[]>([]);
  const [miningIcTimeSeries, setMiningIcTimeSeries] = useState<TimeSeriesData[]>([]);

  const miningWsRef = useRef<WebSocket | null>(null);
  const miningPollingRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const miningMockTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const miningDataPointsRef = useRef(0);

  // Chart data helper
  const pushMiningDataPoint = useCallback(() => {
    miningDataPointsRef.current += 1;
    const n = miningDataPointsRef.current;
    const startDate = new Date('2020-01-01');
    const d = new Date(startDate);
    d.setDate(d.getDate() + n * 7);
    const dateStr = d.toISOString().split('T')[0];

    setMiningEquityCurve((prev) => [
      ...prev,
      { date: dateStr, value: 1 + n * 0.003 + (Math.random() - 0.5) * 0.02 },
    ]);
    setMiningDrawdownCurve((prev) => [
      ...prev,
      { date: dateStr, value: -0.02 - n * 0.001 + (Math.random() - 0.5) * 0.01 },
    ]);
    setMiningIcTimeSeries((prev) => [
      ...prev,
      { date: dateStr, value: 0.05 + Math.sin(n * 0.1) * 0.02 + (Math.random() - 0.5) * 0.01 },
    ]);
  }, []);

  // WS handler for mining
  const handleMiningWsMessage = useCallback(
    (msg: WsMessage) => {
      setMiningTask((prev) => {
        if (!prev) return prev;
        if (
          ['completed', 'failed', 'cancelled'].includes(prev.status) &&
          msg.type === 'progress' &&
          !['completed', 'cancelled'].includes(msg.data.phase)
        ) {
          return prev;
        }
        const updated = { ...prev };
        switch (msg.type) {
          case 'progress':
            updated.progress = msg.data;
            updated.status =
              msg.data.phase === 'completed'
                ? 'completed'
                : msg.data.phase === 'cancelled'
                ? 'cancelled'
                : 'running';
            if (['backtesting', 'analyzing', 'completed'].includes(msg.data.phase)) {
              pushMiningDataPoint();
            }
            break;
          case 'log':
            // Increased frontend log retention limit from 99 to 2000
            updated.logs = [...(updated.logs || []).slice(-2000), msg.data as LogEntry];
            
            // Try to extract factor from log message to show it immediately in the list
            // Pattern: "Added new factor: {name} with expression: {expr}"
            const logMsg = (msg.data as LogEntry).message;
            if (logMsg && logMsg.includes("Added new factor:")) {
              const match = logMsg.match(/Added new factor: (.+?) with expression: (.+)/);
              if (match) {
                const [_, name, expr] = match;
                const currentMetrics = updated.metrics || {
                    ic: 0, icir: 0, rankIc: 0, rankIcir: 0,
                    annualReturn: 0, sharpeRatio: 0, maxDrawdown: 0,
                    totalFactors: 0, highQualityFactors: 0, mediumQualityFactors: 0, lowQualityFactors: 0,
                    top10Factors: []
                };
                
                const currentFactors = currentMetrics.top10Factors || [];
                // Avoid duplicates
                if (!currentFactors.some((f: any) => f.factorName === name)) {
                    const newFactor = {
                        factorName: name,
                        factorExpression: expr,
                        rankIc: 0, rankIcir: 0, ic: 0, icir: 0,
                        annualReturn: 0, sharpeRatio: 0, maxDrawdown: 0, calmarRatio: 0,
                        cumulativeCurve: []
                    };
                    
                    // Recalculate best metrics from the updated list
                    const updatedFactors = [newFactor, ...currentFactors];
                    const bestFactor = updatedFactors.reduce((best, current) => {
                        // Prioritize RankIC, but handle potential missing values
                        const bestScore = best.rankIc || 0;
                        const currentScore = current.rankIc || 0;
                        return currentScore > bestScore ? current : best;
                    }, updatedFactors[0]);

                    updated.metrics = {
                        ...currentMetrics,
                        totalFactors: (currentMetrics.totalFactors || 0) + 1,
                        // Prepend new factor to the list so user sees it immediately
                        top10Factors: updatedFactors,
                        // Update best factor metrics
                        factorName: bestFactor.factorName,
                        rankIc: bestFactor.rankIc ?? 0,
                        rankIcir: bestFactor.rankIcir ?? 0,
                        ic: bestFactor.ic ?? 0,
                        icir: bestFactor.icir ?? 0,
                        annualReturn: bestFactor.annualReturn ?? 0,
                        sharpeRatio: bestFactor.sharpeRatio ?? 0,
                        maxDrawdown: bestFactor.maxDrawdown ?? 0,
                    };
                }
              }
            }
            break;
          case 'metrics':
            updated.metrics = {
              ...(updated.metrics || {} as RealtimeMetrics),
              ...msg.data as RealtimeMetrics
            };
            break;
          case 'result':
            updated.status =
              msg.data.status === 'completed' ||
              msg.data.status === 'failed' ||
              msg.data.status === 'cancelled'
                ? msg.data.status
                : 'failed';
            if (updated.status === 'cancelled') {
              updated.progress = {
                ...updated.progress,
                phase: 'cancelled' as any,
                message: '任务已停止',
                timestamp: new Date().toISOString(),
              };
            }
            if (msg.data.metrics) updated.metrics = msg.data.metrics;
            break;
          case 'trace':
            updated.traceRunId = msg.data.traceRunId;
            updated.traceDir = msg.data.traceDir;
            updated.config = {
              ...updated.config,
              traceRunId: msg.data.traceRunId,
            } as TaskConfig;
            break;
          case 'error':
            updated.status = 'failed';
            updated.logs = [
              ...(updated.logs || []),
              {
                id: generateId(),
                timestamp: new Date().toISOString(),
                level: 'error',
                message: msg.data.error || 'Unknown error',
              },
            ];
            break;
        }
        updated.updatedAt = new Date().toISOString();
        return updated;
      });
    },
    [pushMiningDataPoint],
  );

  useEffect(() => {
    if (miningTask) {
      localStorage.setItem('quantaalpha_active_mining_task', JSON.stringify(miningTask));
    } else {
      localStorage.removeItem('quantaalpha_active_mining_task');
    }
  }, [miningTask]);

  useEffect(() => {
    if (!backendAvailable || !miningTask?.taskId) return;
    getMiningStatus(miningTask.taskId)
      .then((response) => {
        if (response.data?.task) setMiningTask(response.data.task as Task);
      })
      .catch(() => {
        // Keep the locally persisted task visible instead of making controls disappear.
      });
  }, [backendAvailable, miningTask?.taskId]);

  useEffect(() => {
    if (!backendAvailable) return;
    apiListTasks()
      .then((response) => {
        const miningTasks = (response.data?.tasks || []).filter(
          (task) => typeof (task.config as any)?.direction === 'string',
        );
        const candidate =
          miningTasks.find((task) => task.status === 'running') ||
          miningTasks.find(
            (task) => ['cancelled', 'failed'].includes(task.status) && Boolean(task.sessionPath),
          ) ||
          miningTasks[0];
        if (!candidate) return;
        setMiningTask((current) => {
          if (!current) return candidate;
          if (current.status === 'running') return current;
          if (!current.sessionPath && candidate.sessionPath) return candidate;
          return current;
        });
      })
      .catch(() => {
        // The locally persisted task remains available while the backend reconnects.
      });
  }, [backendAvailable]);

  // Start mining (real backend)
  const startRealMining = useCallback(
    async (config: TaskConfig) => {
      try {
        let defaults: any = {};
        try {
          const systemConfig = await getSystemConfig();
          defaults = systemConfig.data?.experimentConfig || {};
        } catch {
          // Fall back to the last Settings-page cache when backend config fetch is unavailable.
        }

        const savedConfig = localStorage.getItem('quantaalpha_config');
        if (!Object.keys(defaults).length && savedConfig) {
          try {
            defaults = JSON.parse(savedConfig);
          } catch {}
        }

        const direction =
          config.useCustomMiningDirection
            ? (getDefaultMiningDirection() || '价量因子挖掘')
            : (config.userInput && config.userInput.trim()) || getDefaultMiningDirection() || '价量因子挖掘';
        const resp = await apiStartMining({
          direction,
          numDirections: config.numDirections || defaults.defaultNumDirections || 1,
          maxRounds: config.maxRounds || defaults.defaultMaxRounds || 1,
          maxLoops: config.maxLoops || defaults.defaultMaxLoops || 1,
          factorsPerHypothesis: config.factorsPerHypothesis || defaults.defaultFactorsPerHypothesis || 3,
          librarySuffix: config.librarySuffix || defaults.defaultLibrarySuffix || undefined,
          qualityGateEnabled: config.qualityGateEnabled ?? defaults.qualityGateEnabled ?? false,
          parallelEnabled: config.parallelExecution ?? defaults.parallelExecution ?? false,
          backtestTimeout: config.backtestTimeout || defaults.backtestTimeout || undefined,
          promptPack: config.promptPack || defaults.promptPack || 'zh_quant_v1',
          minuteQuickTest: config.minuteQuickTest,
        });
        if (!resp.success || !resp.data) throw new Error(resp.error || 'Failed');

        const taskData = resp.data.task as Task;
        // Initialize metrics with empty top10Factors to avoid stale data
        if (taskData.metrics) {
            taskData.metrics.top10Factors = [];
            taskData.metrics.totalFactors = 0;
            taskData.metrics.highQualityFactors = 0;
            taskData.metrics.mediumQualityFactors = 0;
            taskData.metrics.lowQualityFactors = 0;
        }
        setMiningTask(taskData);
        setMiningEquityCurve([]);
        setMiningDrawdownCurve([]);
        setMiningIcTimeSeries([]);
        miningDataPointsRef.current = 0;

        // WebSocket
        const ws = connectMiningWs(
          resp.data.taskId,
          handleMiningWsMessage,
          () => {
            getMiningStatus(resp.data!.taskId).then((r) => {
              if (r.data?.task) setMiningTask(r.data.task as Task);
            });
          },
        );
        miningWsRef.current = ws;

        // Polling fallback
        miningPollingRef.current = setInterval(async () => {
          try {
            const r = await getMiningStatus(resp.data!.taskId);
            if (r.data?.task) {
              const t = r.data.task as Task;
              setMiningTask((prev) => {
                if (!prev) return t;
                return {
                  ...prev,
                  status: t.status,
                  progress: t.progress || prev.progress,
                  metrics: (t.metrics && Object.keys(t.metrics).length > 0) ? t.metrics : prev.metrics,
                  traceRunId: t.traceRunId || prev.traceRunId,
                  traceDir: t.traceDir || prev.traceDir,
                  sessionPath: t.sessionPath || prev.sessionPath,
                  updatedAt: t.updatedAt,
                };
              });
              if (t.status === 'completed' || t.status === 'failed' || t.status === 'cancelled') {
                setMiningTask(t);
                clearInterval(miningPollingRef.current!);
                miningPollingRef.current = null;
              }
            }
          } catch {
            // ignore
          }
        }, 10000);
      } catch (err: any) {
        console.error('Failed to start mining task:', err);
        setMiningTask({
          taskId: generateId(),
          status: 'failed',
          config,
          progress: {
            phase: 'failed' as any,
            currentRound: 0,
            totalRounds: config.maxRounds || 1,
            progress: 0,
            message: `启动失败：${err?.message || '后端不可用'}`,
            timestamp: new Date().toISOString(),
          },
          logs: [],
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString(),
        });
      }
    },
    [handleMiningWsMessage],
  );

  // Mock mining fallback
  const startMockMining = useCallback(
    (config: TaskConfig) => {
      const newTask: Task = {
        taskId: generateId(),
        status: 'running',
        config,
        progress: {
          phase: 'parsing',
          currentRound: 0,
          totalRounds: config.maxRounds || 7,
          progress: 0,
          message: '正在解析用户需求...',
          timestamp: new Date().toISOString(),
        },
        logs: [],
        createdAt: new Date().toISOString(),
        updatedAt: new Date().toISOString(),
      };
      setMiningTask(newTask);
      setMiningEquityCurve([]);
      setMiningDrawdownCurve([]);
      setMiningIcTimeSeries([]);
      miningDataPointsRef.current = 0;
      if (miningMockTimerRef.current) {
        clearInterval(miningMockTimerRef.current);
        miningMockTimerRef.current = null;
      }

      const phases = ['parsing', 'planning', 'evolving', 'backtesting', 'analyzing', 'completed'] as const;
      let phaseIdx = 0;
      let progress = 0;
      let round = 1;

      const logMessages: Record<string, string[]> = {
        parsing: ['解析需求关键词...', '识别策略类型...', '生成研究方向...'],
        planning: ['规划探索路径...', '初始化进化框架...', '准备种子因子...'],
        evolving: ['生成因子假设...', '构建表达式...', '计算因子值...', '评估质量...'],
        backtesting: ['执行回测计算...', '计算IC指标...', '评估收益曲线...', '分析因子质量...'],
        analyzing: ['综合分析结果...', '生成评估报告...', '优化因子组合...'],
        completed: ['任务完成!', '结果已生成!'],
      };

      const interval = setInterval(() => {
        progress += 10 + Math.random() * 15;
        if (progress >= 100 && phaseIdx < phases.length - 1) {
          phaseIdx++;
          progress = 0;
          if (phases[phaseIdx] === 'evolving') round++;
        }
        const phase = phases[phaseIdx];
        const msgs = logMessages[phase];
        const msg = msgs[Math.floor(Math.random() * msgs.length)];

        const dp = miningDataPointsRef.current;
        const metrics: RealtimeMetrics | undefined =
          ['backtesting', 'analyzing', 'completed'].includes(phase)
            ? {
                ic: 0.05 + Math.random() * 0.03,
                icir: 0.5 + Math.random() * 0.3,
                rankIc: 0.04 + Math.random() * 0.03,
                rankIcir: 0.45 + Math.random() * 0.3,
                annualReturn: 0.12 + Math.random() * 0.08,
                sharpeRatio: 1.2 + Math.random() * 0.5,
                maxDrawdown: -(0.08 + Math.random() * 0.05),
                totalFactors: Math.min(50 + dp * 2, 80),
                highQualityFactors: Math.min(15 + Math.floor(dp * 0.7), 25),
                mediumQualityFactors: Math.min(20 + Math.floor(dp * 0.8), 30),
                lowQualityFactors: Math.min(10 + Math.floor(dp * 0.5), 20),
              }
            : undefined;

        if (['backtesting', 'analyzing', 'completed'].includes(phase)) {
          pushMiningDataPoint();
        }

        setMiningTask((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            status: phase === 'completed' ? 'completed' : 'running',
            progress: {
              phase: phase as any,
              currentRound: round,
              totalRounds: config.maxRounds || 7,
              progress,
              message: msg,
              timestamp: new Date().toISOString(),
            },
            metrics,
            logs: [
              ...(prev.logs || []),
              {
                id: generateId(),
                timestamp: new Date().toISOString(),
                level: (Math.random() > 0.95 ? 'warning' : 'info') as 'warning' | 'info',
                message: msg,
              },
            ].slice(-30),
            updatedAt: new Date().toISOString(),
          };
        });

        if (phase === 'completed') {
          clearInterval(interval);
          miningMockTimerRef.current = null;
        }
      }, 300);
      miningMockTimerRef.current = interval;
    },
    [pushMiningDataPoint],
  );

  // Public start mining
  const startMining = useCallback(
    (config: TaskConfig) => {
      if (backendAvailable) {
        startRealMining(config);
      } else {
        startMockMining(config);
      }
    },
    [backendAvailable, startRealMining, startMockMining],
  );

  // Stop mining
  const stopMining = useCallback(async () => {
    if (!miningTask) return;
    miningWsRef.current?.close();
    miningWsRef.current = null;
    if (miningPollingRef.current) {
      clearInterval(miningPollingRef.current);
      miningPollingRef.current = null;
    }
    if (miningMockTimerRef.current) {
      clearInterval(miningMockTimerRef.current);
      miningMockTimerRef.current = null;
    }
    if (backendAvailable) {
      try {
        const response = await apiCancelMining(miningTask.taskId);
        if (response.data?.task) {
          setMiningTask(response.data.task as Task);
          return;
        }
      } catch {
        // ignore
      }
    }
    setMiningTask((prev) => (
      prev
        ? {
            ...prev,
            status: 'cancelled',
            progress: {
              ...prev.progress,
              phase: 'cancelled' as any,
              message: '任务已停止',
              timestamp: new Date().toISOString(),
            },
            updatedAt: new Date().toISOString(),
          }
        : prev
    ));
  }, [miningTask, backendAvailable]);

  const resumeMining = useCallback(async () => {
    if (!miningTask || !backendAvailable) return;
    try {
      const response = await apiResumeMining(miningTask.taskId, miningTask);
      if (!response.success || !response.data) throw new Error(response.error || '恢复任务失败');
      setMiningTask(response.data.task as Task);
      miningWsRef.current?.close();
      miningWsRef.current = connectMiningWs(
        miningTask.taskId,
        handleMiningWsMessage,
        () => {
          getMiningStatus(miningTask.taskId).then((result) => {
            if (result.data?.task) setMiningTask(result.data.task as Task);
          });
        },
      );
      if (miningPollingRef.current) clearInterval(miningPollingRef.current);
      miningPollingRef.current = setInterval(async () => {
        try {
          const result = await getMiningStatus(miningTask.taskId);
          if (!result.data?.task) return;
          const task = result.data.task as Task;
          setMiningTask(task);
          if (['completed', 'failed', 'cancelled'].includes(task.status)) {
            clearInterval(miningPollingRef.current!);
            miningPollingRef.current = null;
          }
        } catch {
          // WebSocket remains the primary update path.
        }
      }, 10000);
    } catch (error) {
      console.error('Failed to resume mining task:', error);
    }
  }, [miningTask, backendAvailable, handleMiningWsMessage]);

  // Reset mining task
  const resetMiningTask = useCallback(() => {
    // Ensure stopped first
    miningWsRef.current?.close();
    miningWsRef.current = null;
    if (miningPollingRef.current) {
      clearInterval(miningPollingRef.current);
      miningPollingRef.current = null;
    }
    if (miningMockTimerRef.current) {
      clearInterval(miningMockTimerRef.current);
      miningMockTimerRef.current = null;
    }
    setMiningTask(null);
    localStorage.removeItem('quantaalpha_active_mining_task');
    setMiningEquityCurve([]);
    setMiningDrawdownCurve([]);
    setMiningIcTimeSeries([]);
  }, []);

  // Permanently dismiss a stopped run from the resume queue. Run artifacts and
  // factor results remain on disk; only the task's recovery eligibility ends.
  const endMining = useCallback(async () => {
    if (!miningTask || !['cancelled', 'failed'].includes(miningTask.status)) return;
    if (backendAvailable) {
      await apiEndMining(miningTask.taskId);
    }
    resetMiningTask();
  }, [miningTask, backendAvailable, resetMiningTask]);

  // ==================================================================
  // SINGLE-FACTOR EVALUATION
  // ==================================================================
  const [backtestTask, setBacktestTask] = useState<BacktestTask | null>(null);
  const [backtestLogs, setBacktestLogs] = useState<LogEntry[]>([]);

  const backtestWsRef = useRef<WebSocket | null>(null);
  const backtestPollingRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // WS handler for evaluation
  // IMPORTANT: setBacktestLogs must NOT be inside setBacktestTask's updater function,
  // because React StrictMode double-invokes updater functions in development mode,
  // which would cause every log entry to be added twice.
  const handleBacktestWsMessage = useCallback((msg: WsMessage) => {
    switch (msg.type) {
      case 'progress':
        setBacktestTask((prev) => {
          if (!prev) return prev;
          return { ...prev, progress: msg.data, updatedAt: new Date().toISOString() };
        });
        break;
      case 'log':
        setBacktestLogs((l) => [...l.slice(-499), msg.data as LogEntry]);
        break;
      case 'metrics':
        setBacktestTask((prev) => {
          if (!prev) return prev;
          return { ...prev, metrics: msg.data, updatedAt: new Date().toISOString() };
        });
        break;
      case 'result':
        setBacktestTask((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            status: msg.data.status === 'completed' ? 'completed' : 'failed',
            metrics: msg.data.metrics || prev.metrics,
            updatedAt: new Date().toISOString(),
          };
        });
        break;
      case 'error':
        setBacktestTask((prev) => {
          if (!prev) return prev;
          return { ...prev, status: 'failed', updatedAt: new Date().toISOString() };
        });
        break;
    }
  }, []);

  // Start evaluation
  const startBacktestTask = useCallback(
    async (params: EvaluationStartParams) => {
      setBacktestLogs([]);
      const resp = await apiStartEvaluation(params);
      if (!resp.success || !resp.data) throw new Error(resp.error || 'Failed');

      const taskData = resp.data.task as unknown as BacktestTask;
      setBacktestTask(taskData);

      // WebSocket
      const ws = connectMiningWs(
        resp.data.taskId,
        handleBacktestWsMessage,
        () => {
          getEvaluationStatus(resp.data!.taskId).then((r) => {
            if (r.data?.task) setBacktestTask(r.data.task as unknown as BacktestTask);
          });
        },
      );
      backtestWsRef.current = ws;

      // Polling fallback
      backtestPollingRef.current = setInterval(async () => {
        try {
          const r = await getEvaluationStatus(resp.data!.taskId);
          if (r.data?.task) {
            const t = r.data.task as unknown as BacktestTask;

            // Always sync progress from polling (in case WS missed updates)
            setBacktestTask((prev) => {
              if (!prev) return t;
              return {
                ...prev,
                status: t.status,
                progress: t.progress || prev.progress,
                metrics: (t.metrics && Object.keys(t.metrics).length > 0) ? t.metrics : prev.metrics,
                updatedAt: t.updatedAt,
              };
            });

            if (t.status === 'completed' || t.status === 'failed' || t.status === 'cancelled') {
              // Final update: sync task + logs from backend (in case WS missed some)
              setBacktestTask(t);
              if (t.logs && t.logs.length > 0) {
                setBacktestLogs(t.logs.slice(-500));
              }
              clearInterval(backtestPollingRef.current!);
              backtestPollingRef.current = null;
            }
          }
        } catch {
          // ignore
        }
      }, 5000);
    },
    [handleBacktestWsMessage],
  );

  // Stop evaluation
  const stopBacktestTask = useCallback(async () => {
    if (!backtestTask) return;
    backtestWsRef.current?.close();
    backtestWsRef.current = null;
    if (backtestPollingRef.current) {
      clearInterval(backtestPollingRef.current);
      backtestPollingRef.current = null;
    }
    try {
      await apiCancelEvaluation(backtestTask.taskId);
    } catch {
      // ignore
    }
    setBacktestTask((prev) => (prev ? { ...prev, status: 'cancelled' } : prev));
  }, [backtestTask]);

  // ==================================================================
  // Context value
  // ==================================================================
  const value: TaskContextValue = {
    backendAvailable,
    // Mining
    miningTask,
    miningEquityCurve,
    miningDrawdownCurve,
    miningIcTimeSeries,
    startMining,
    stopMining,
    resumeMining,
    endMining,
    resetMiningTask,

    // ---- Backtest ----
    backtestTask,
    backtestLogs,
    startBacktestTask,
    stopBacktestTask,
  };

  return <TaskContext.Provider value={value}>{children}</TaskContext.Provider>;
};

// ========================== Hook ==========================

export function useTaskContext(): TaskContextValue {
  const ctx = useContext(TaskContext);
  if (!ctx) throw new Error('useTaskContext must be used inside <TaskProvider>');
  return ctx;
}
