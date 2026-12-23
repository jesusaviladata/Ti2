"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT_KEYS } from "@/hooks/useAgents";
import { agentCleanupService } from "@/services/agent-cleanup.service";

export function useSimulateAgentCleanup() {
  return useMutation({ mutationFn: agentCleanupService.simulate });
}

export function useExecuteAgentCleanup() {
  return useMutation({ mutationFn: agentCleanupService.execute });
}

export function useSaveCleanupSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: agentCleanupService.saveSettings,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: AGENT_KEYS.all }),
  });
}

export function useCleanupExecutions(agentId: string | null) {
  return useQuery({
    queryKey: ["agent-cleanup-executions", agentId],
    queryFn: () => agentCleanupService.executions(agentId!),
    enabled: Boolean(agentId),
    refetchInterval: (query) => (query.state.data?.items.some((item) => item.status === "running") ? 5_000 : 30_000),
  });
}
