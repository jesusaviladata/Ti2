import api from "@/lib/api";
import type { AgentCleanupExecution, AgentCleanupSchedule, AgentCleanupSettings } from "@/types/agent";

export const agentCleanupService = {
  async simulate(body: { agentId: string; includeRecent?: boolean }): Promise<{ jobId: string }> {
    const { data } = await api.post("/api/v1/cleanup/agent/simulations", body);
    return data;
  },

  async saveSettings({ agentId, ...body }: { agentId: string; minAgeDays: number; targets: string[]; schedule: AgentCleanupSchedule }): Promise<AgentCleanupSettings> {
    const { data } = await api.put(`/api/v1/cleanup/agent/${agentId}/settings`, body);
    return data;
  },

  async executions(agentId: string): Promise<{ items: AgentCleanupExecution[] }> {
    const { data } = await api.get(`/api/v1/cleanup/agent/${agentId}/executions`);
    return data;
  },

  async execute(simulationJobId: string): Promise<{ jobId: string }> {
    const { data } = await api.post("/api/v1/cleanup/agent/executions", { simulationJobId });
    return data;
  },
};
