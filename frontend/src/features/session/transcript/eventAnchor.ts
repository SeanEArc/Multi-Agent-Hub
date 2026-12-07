/** The id of a transcript row that starts a turn, so the history can scroll to it. */
export function eventAnchor(eventId: number): string {
  return `event-${eventId}`;
}
