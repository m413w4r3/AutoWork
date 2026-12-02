import { useState } from "react";
import type { FormEvent } from "react";

import { toWorkshopApiError } from "../api/client";
import { useAssignHumanTask, useCreateTask } from "../api/tasks";
import { describeTaskError } from "./errors";

function newHumanTaskKey(): string {
  const suffix =
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  return `human-${suffix}`;
}

export function CreateHumanTaskForm({
  investigationId,
  onTaskCreated,
}: {
  investigationId: string;
  onTaskCreated: (taskId: string) => void;
}) {
  const create = useCreateTask(investigationId);
  const assign = useAssignHumanTask(investigationId);
  const [title, setTitle] = useState("");
  const [question, setQuestion] = useState("");
  const [objective, setObjective] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const busy = create.isPending || assign.isPending;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedTitle = title.trim();
    if (trimmedTitle === "") return;
    setMessage(null);
    setErrorMessage(null);

    let createdTask:
      Awaited<ReturnType<typeof create.mutateAsync>>["task"] | null = null;
    try {
      const result = await create.mutateAsync({
        task_key: newHumanTaskKey(),
        title: trimmedTitle,
        ...(question.trim() === "" ? {} : { question: question.trim() }),
        ...(objective.trim() === "" ? {} : { objective: objective.trim() }),
        ready_for_human: true,
      });
      createdTask = result.task;
      const claimed = await assign.mutateAsync({
        taskId: createdTask.id,
        actorId: createdTask.created_by.actor_id,
        expectedStatusVersion: createdTask.status_version,
      });
      onTaskCreated(claimed.task.id);
      setTitle("");
      setQuestion("");
      setObjective("");
      setMessage("Tâche créée et prise en charge.");
    } catch (error) {
      if (createdTask !== null) onTaskCreated(createdTask.id);
      const reason = describeTaskError(toWorkshopApiError(error));
      setErrorMessage(
        createdTask === null
          ? `Création impossible : ${reason}`
          : `Tâche créée et prête, mais la prise a échoué : ${reason}`,
      );
    }
  }

  return (
    <form className="m24-human-task-form" onSubmit={submit}>
      <h4>Nouvelle tâche humaine</h4>
      <label>
        Titre
        <input
          required
          value={title}
          onChange={(event) => setTitle(event.target.value)}
          maxLength={240}
        />
      </label>
      <label>
        Question (facultatif)
        <textarea
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          rows={2}
        />
      </label>
      <label>
        Objectif (facultatif)
        <textarea
          value={objective}
          onChange={(event) => setObjective(event.target.value)}
          rows={2}
        />
      </label>
      <button
        type="submit"
        className="m24-action"
        disabled={busy || title.trim() === ""}
      >
        {busy ? "Création…" : "Créer et prendre"}
      </button>
      {message === null ? null : <p role="status">{message}</p>}
      {errorMessage === null ? null : <p role="alert">{errorMessage}</p>}
    </form>
  );
}
