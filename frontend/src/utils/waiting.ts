/** What a queued run waits for, as the page says it.
 *
 *  Shared so the runs list, the embedded run list and the run drawer cannot
 *  drift apart: they all showed "waiting for cards" for every kind of wait,
 *  which is right for a busy cluster and wrong — misleading, and the reason
 *  people looked in the wrong place — for a pod no node matches.
 */
export const WAITING: Record<string, string> = {
  cards: 'runs.waitingCards',
  node_port: 'runs.waitingPort',
  image: 'runs.waitingImage',
  placement: 'runs.waitingPlacement',
}

export const WAITING_HINTS: Record<string, string> = {
  cards: 'runs.waitingCardsHint',
  node_port: 'runs.waitingPortHint',
  image: 'runs.waitingImageHint',
  placement: 'runs.waitingPlacementHint',
}
