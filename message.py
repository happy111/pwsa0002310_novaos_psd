Request POST /api/spaces/{space_id}/sessions/{session_id}/turns with with kind, message, and evidence_ids. For 5 Whys, include the required step inputs such as gap_id, why_question, and customer_segment.

Owner ID: Don’t send it in the payload. The backend gets the user ID and role from authentication and checks session ownership.

Memory and history: Reuse the same session_id for follow-up messages. The agent/runtime uses that session for conversation context. The backend stores user messages and final agent replies for chat history; the f
rontend does not send or manage agent memory.

Progress: The stream starts with turn.accepted, which provides job_id and agent. If the stream disconnects, fetch the session to find active_turn, then poll /api/spaces/{space_id}/jobs/{job_id}/progress?agent={agent} until the state is no longer running.
