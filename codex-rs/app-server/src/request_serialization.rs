use std::collections::HashMap;
use std::collections::VecDeque;
use std::future::Future;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::Arc;

use codex_app_server_protocol::ClientRequestSerializationScope;
use codex_app_server_protocol::ThreadResumeParams;
use codex_diagnostics::Gauge;
use codex_diagnostics::GaugeGuard;
use futures::stream::FuturesUnordered;
use futures::stream::StreamExt;
use tokio::sync::Mutex;
use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;
use tracing::Instrument;

use crate::connection_rpc_gate::ConnectionRpcGate;
use crate::outgoing_message::ConnectionId;

type BoxFutureUnit = Pin<Box<dyn Future<Output = ()> + Send + 'static>>;

static QUEUED_REQUESTS: Gauge = Gauge::new("app.requests.queued");

#[derive(Clone, Debug, Eq, Hash, PartialEq)]
pub(crate) enum RequestSerializationQueueKey {
    Global(&'static str),
    Thread {
        thread_id: String,
    },
    ThreadPath {
        path: PathBuf,
    },
    CommandExecProcess {
        connection_id: ConnectionId,
        process_id: String,
    },
    Process {
        connection_id: ConnectionId,
        process_handle: String,
    },
    FuzzyFileSearchSession {
        session_id: String,
    },
    FsWatch {
        connection_id: ConnectionId,
        watch_id: String,
    },
    McpOauth {
        server_name: String,
    },
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum RequestSerializationAccess {
    Exclusive,
    SharedRead,
}

impl RequestSerializationQueueKey {
    pub(crate) fn from_scope(
        connection_id: ConnectionId,
        scope: ClientRequestSerializationScope,
    ) -> (Self, RequestSerializationAccess) {
        match scope {
            ClientRequestSerializationScope::Global(name) => {
                (Self::Global(name), RequestSerializationAccess::Exclusive)
            }
            ClientRequestSerializationScope::GlobalSharedRead(name) => {
                (Self::Global(name), RequestSerializationAccess::SharedRead)
            }
            ClientRequestSerializationScope::Thread { thread_id } => (
                Self::Thread { thread_id },
                RequestSerializationAccess::Exclusive,
            ),
            ClientRequestSerializationScope::ThreadPath { path } => (
                Self::ThreadPath { path },
                RequestSerializationAccess::Exclusive,
            ),
            ClientRequestSerializationScope::CommandExecProcess { process_id } => (
                Self::CommandExecProcess {
                    connection_id,
                    process_id,
                },
                RequestSerializationAccess::Exclusive,
            ),
            ClientRequestSerializationScope::Process { process_handle } => (
                Self::Process {
                    connection_id,
                    process_handle,
                },
                RequestSerializationAccess::Exclusive,
            ),
            ClientRequestSerializationScope::FuzzyFileSearchSession { session_id } => (
                Self::FuzzyFileSearchSession { session_id },
                RequestSerializationAccess::Exclusive,
            ),
            ClientRequestSerializationScope::FsWatch { watch_id } => (
                Self::FsWatch {
                    connection_id,
                    watch_id,
                },
                RequestSerializationAccess::Exclusive,
            ),
            ClientRequestSerializationScope::McpOauth { server_name } => (
                Self::McpOauth { server_name },
                RequestSerializationAccess::Exclusive,
            ),
        }
    }
}

#[derive(Default)]
pub(crate) enum ThreadLoad {
    #[default]
    Other,
    Metadata,
    FullRead,
    FullResume(Arc<ThreadResumeParams>, CancellationToken),
}

struct ResumeQueue {
    queues: RequestSerializationQueues,
    key: RequestSerializationQueueKey,
    changed: Arc<Notify>,
    params: Arc<ThreadResumeParams>,
    disconnect: CancellationToken,
}

tokio::task_local! {
    static RESUME_QUEUE: ResumeQueue;
}

/// Only open this window during a warm resume's read-only hydration phase.
/// Metadata can pass identical re-attachments, never an intervening mutation.
/// Join admitted reads before continuing with listener subscription and delivery.
pub(crate) async fn hydrate_running_thread<T>(load: impl Future<Output = T>) -> Option<T> {
    let Ok((queues, key, changed, params, disconnect)) = RESUME_QUEUE.try_with(|q| {
        (
            q.queues.clone(),
            q.key.clone(),
            q.changed.clone(),
            q.params.clone(),
            q.disconnect.clone(),
        )
    }) else {
        return Some(load.await);
    };
    queues
        .run_with_metadata(&key, &changed, Some(&params), async {
            tokio::select! {
                biased;
                () = disconnect.cancelled() => None,
                result = load => Some(result),
            }
        })
        .await
}

pub(crate) struct QueuedInitializedRequest {
    pub(crate) thread_load: ThreadLoad,
    gate: Option<Arc<ConnectionRpcGate>>,
    future: BoxFutureUnit,
}

impl QueuedInitializedRequest {
    pub(crate) fn new(
        gate: Arc<ConnectionRpcGate>,
        future: impl Future<Output = ()> + Send + 'static,
    ) -> Self {
        Self {
            thread_load: ThreadLoad::Other,
            gate: Some(gate),
            future: Box::pin(future),
        }
    }

    fn new_background(future: impl Future<Output = ()> + Send + 'static) -> Self {
        Self {
            thread_load: ThreadLoad::Other,
            gate: None,
            future: Box::pin(future),
        }
    }

    pub(crate) async fn run(self) {
        let Self { gate, future, .. } = self;
        match gate {
            Some(gate) => gate.run(future).await,
            None => future.await,
        }
    }
}

struct QueuedSerializedRequest {
    access: RequestSerializationAccess,
    request: QueuedInitializedRequest,
    _diagnostics_guard: GaugeGuard,
}

struct RequestSerializationQueue {
    requests: VecDeque<QueuedSerializedRequest>,
    changed: Arc<Notify>,
}

#[derive(Clone, Default)]
pub(crate) struct RequestSerializationQueues {
    inner: Arc<Mutex<HashMap<RequestSerializationQueueKey, RequestSerializationQueue>>>,
}

impl RequestSerializationQueues {
    /// Release requests whose connection closed while they waited in a queue.
    pub(crate) async fn discard_closed(&self) {
        let mut queues = self.inner.lock().await;
        for queue in queues.values_mut() {
            let previous_len = queue.requests.len();
            queue.requests.retain(|request| {
                !request
                    .request
                    .gate
                    .as_ref()
                    .is_some_and(|gate| gate.is_closed())
            });
            if queue.requests.len() != previous_len {
                queue.changed.notify_one();
            }
        }
    }

    /// Enqueue app-owned work alongside RPCs that mutate the same serialized resource.
    pub(crate) async fn enqueue_background(
        &self,
        key: RequestSerializationQueueKey,
        access: RequestSerializationAccess,
        future: impl Future<Output = ()> + Send + 'static,
    ) {
        self.enqueue(
            key,
            access,
            QueuedInitializedRequest::new_background(future),
        )
        .await;
    }

    pub(crate) async fn enqueue(
        &self,
        key: RequestSerializationQueueKey,
        access: RequestSerializationAccess,
        request: QueuedInitializedRequest,
    ) {
        let request = QueuedSerializedRequest {
            access,
            request,
            _diagnostics_guard: QUEUED_REQUESTS.track(),
        };
        let should_spawn = {
            let mut queues = self.inner.lock().await;
            match queues.get_mut(&key) {
                Some(queue) => {
                    queue.requests.push_back(request);
                    queue.changed.notify_one();
                    false
                }
                None => {
                    let mut requests = VecDeque::new();
                    requests.push_back(request);
                    let queue = RequestSerializationQueue {
                        requests,
                        changed: Arc::new(Notify::new()),
                    };
                    queues.insert(key.clone(), queue);
                    true
                }
            }
        };

        if should_spawn {
            let queues = self.clone();
            let span = tracing::debug_span!("app_server.serialized_request_queue", ?key);
            tokio::spawn(async move { queues.drain(key).await }.instrument(span));
        }
    }

    /// Keep a single history load in flight. Only metadata may pass queued reads.
    /// A resume is a barrier except for identical reattachments during warm hydration.
    /// Join admitted reads before releasing this queue to a writer.
    async fn run_with_metadata<T>(
        &self,
        key: &RequestSerializationQueueKey,
        changed: &Notify,
        resume: Option<&ThreadResumeParams>,
        load: impl Future<Output = T>,
    ) -> T {
        let mut reads = FuturesUnordered::new();
        tokio::pin!(load);
        changed.notify_one();
        let result = loop {
            tokio::select! {
                biased;
                result = &mut load => break result,
                Some(()) = reads.next(), if !reads.is_empty() => {},
                () = changed.notified() => {
                    let mut queues = self.inner.lock().await;
                    let Some(queue) = queues.get_mut(key) else { continue };
                    let mut i = 0;
                    while let Some(next) = queue.requests.get(i) {
                        match &next.request.thread_load {
                            ThreadLoad::FullRead => i += 1,
                            ThreadLoad::FullResume(other, _) if resume == Some(other.as_ref()) => i += 1,
                            ThreadLoad::Metadata => {
                                let Some(read) = queue.requests.remove(i) else { break };
                                reads.push(read.request.run());
                            }
                            _ => break,
                        }
                    }
                }
            }
        };
        while reads.next().await.is_some() {}
        result
    }

    async fn drain(self, key: RequestSerializationQueueKey) {
        loop {
            let (requests, changed) = {
                let mut queues = self.inner.lock().await;
                let Some(queue) = queues.get_mut(&key) else {
                    return;
                };
                match queue.requests.pop_front() {
                    Some(request) => {
                        let access = request.access;
                        let mut requests = vec![request];
                        if access == RequestSerializationAccess::SharedRead {
                            while queue.requests.front().is_some_and(|request| {
                                request.access == RequestSerializationAccess::SharedRead
                            }) {
                                let Some(request) = queue.requests.pop_front() else {
                                    break;
                                };
                                requests.push(request);
                            }
                        }
                        (requests, Arc::clone(&queue.changed))
                    }
                    None => {
                        queues.remove(&key);
                        return;
                    }
                }
            };

            if requests[0].access == RequestSerializationAccess::Exclusive {
                for request in requests {
                    match &request.request.thread_load {
                        ThreadLoad::FullRead => {
                            self.run_with_metadata(&key, &changed, None, request.request.run())
                                .await;
                        }
                        ThreadLoad::FullResume(params, disconnect) => {
                            let queue = ResumeQueue {
                                queues: self.clone(),
                                key: key.clone(),
                                changed: changed.clone(),
                                params: params.clone(),
                                disconnect: disconnect.clone(),
                            };
                            RESUME_QUEUE.scope(queue, request.request.run()).await;
                        }
                        _ => request.request.run().await,
                    }
                }
                continue;
            }

            let mut running_reads = requests
                .into_iter()
                .map(|request| request.request.run())
                .collect::<FuturesUnordered<_>>();

            loop {
                tokio::select! {
                    Some(()) = running_reads.next() => {
                        if running_reads.is_empty() {
                            break;
                        }
                    }
                    () = changed.notified() => {
                        let requests = {
                            let mut queues = self.inner.lock().await;
                            let Some(queue) = queues.get_mut(&key) else {
                                return;
                            };
                            let mut requests = Vec::new();
                            while queue.requests.front().is_some_and(|request| {
                                request.access == RequestSerializationAccess::SharedRead
                            }) {
                                let Some(request) = queue.requests.pop_front() else {
                                    break;
                                };
                                requests.push(request);
                            }
                            requests
                        };

                        for request in requests {
                            running_reads.push(request.request.run());
                        }
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use codex_app_server_protocol::ClientRequest;
    use codex_app_server_protocol::ConfigBatchWriteParams;
    use codex_app_server_protocol::HooksListParams;
    use codex_app_server_protocol::RequestId;
    use pretty_assertions::assert_eq;
    use std::sync::Arc;
    use tokio::sync::broadcast;
    use tokio::sync::mpsc;
    use tokio::sync::oneshot;
    use tokio::time::Duration;
    use tokio::time::timeout;

    const FIRST_REQUEST_VALUE: i32 = 1;
    const SECOND_REQUEST_VALUE: i32 = 2;
    const THIRD_REQUEST_VALUE: i32 = 3;

    fn gate() -> Arc<ConnectionRpcGate> {
        Arc::new(ConnectionRpcGate::new())
    }

    fn queue_drain_timeout() -> Duration {
        Duration::from_secs(/*secs*/ 1)
    }

    fn shutdown_wait_timeout() -> Duration {
        Duration::from_millis(/*millis*/ 50)
    }

    #[tokio::test]
    async fn same_key_requests_run_fifo() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("test");
        let gate = gate();
        let (tx, mut rx) = mpsc::unbounded_channel();

        for value in [
            FIRST_REQUEST_VALUE,
            SECOND_REQUEST_VALUE,
            THIRD_REQUEST_VALUE,
        ] {
            let tx = tx.clone();
            queues
                .enqueue(
                    key.clone(),
                    RequestSerializationAccess::Exclusive,
                    QueuedInitializedRequest::new(Arc::clone(&gate), async move {
                        tx.send(value).expect("receiver should be open");
                    }),
                )
                .await;
        }
        drop(tx);

        let mut values = Vec::new();
        while let Some(value) = timeout(queue_drain_timeout(), rx.recv())
            .await
            .expect("timed out waiting for queued request")
        {
            values.push(value);
        }

        assert_eq!(
            values,
            vec![
                FIRST_REQUEST_VALUE,
                SECOND_REQUEST_VALUE,
                THIRD_REQUEST_VALUE
            ]
        );
    }

    #[tokio::test]
    async fn different_keys_run_concurrently() {
        let queues = RequestSerializationQueues::default();
        let (blocked_tx, blocked_rx) = oneshot::channel::<()>();
        let (ran_tx, ran_rx) = oneshot::channel::<()>();

        queues
            .enqueue(
                RequestSerializationQueueKey::Global("blocked"),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    let _ = blocked_rx.await;
                }),
            )
            .await;
        queues
            .enqueue(
                RequestSerializationQueueKey::Global("other"),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    ran_tx.send(()).expect("receiver should be open");
                }),
            )
            .await;

        timeout(queue_drain_timeout(), ran_rx)
            .await
            .expect("other key should not be blocked")
            .expect("sender should be open");
        blocked_tx
            .send(())
            .expect("blocked request should be waiting");
    }

    #[tokio::test]
    async fn closed_gate_request_is_skipped_and_following_requests_continue() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("test");
        let live_gate = gate();
        let closed_gate = gate();
        closed_gate.close().await;
        let (tx, mut rx) = mpsc::unbounded_channel();
        let (blocked_tx, blocked_rx) = oneshot::channel::<()>();

        {
            let tx = tx.clone();
            queues
                .enqueue(
                    key.clone(),
                    RequestSerializationAccess::Exclusive,
                    QueuedInitializedRequest::new(Arc::clone(&live_gate), async move {
                        tx.send(FIRST_REQUEST_VALUE)
                            .expect("receiver should be open");
                        let _ = blocked_rx.await;
                    }),
                )
                .await;
        }
        {
            let tx = tx.clone();
            queues
                .enqueue(
                    key.clone(),
                    RequestSerializationAccess::Exclusive,
                    QueuedInitializedRequest::new(closed_gate, async move {
                        tx.send(SECOND_REQUEST_VALUE)
                            .expect("receiver should be open");
                    }),
                )
                .await;
        }
        {
            let tx = tx.clone();
            queues
                .enqueue(
                    key,
                    RequestSerializationAccess::Exclusive,
                    QueuedInitializedRequest::new(live_gate, async move {
                        tx.send(THIRD_REQUEST_VALUE)
                            .expect("receiver should be open");
                    }),
                )
                .await;
        }
        drop(tx);

        assert_eq!(
            timeout(queue_drain_timeout(), rx.recv())
                .await
                .expect("timed out waiting for first request"),
            Some(FIRST_REQUEST_VALUE)
        );
        blocked_tx
            .send(())
            .expect("blocked request should be waiting");

        let mut values = Vec::new();
        while let Some(value) = timeout(queue_drain_timeout(), rx.recv())
            .await
            .expect("timed out waiting for queue to drain")
        {
            values.push(value);
        }

        assert_eq!(values, vec![THIRD_REQUEST_VALUE]);
    }

    #[tokio::test]
    async fn shutdown_of_live_gate_skips_already_queued_requests() {
        let queues = RequestSerializationQueues::default();
        let admission = crate::turn_admission::TurnAdmission::default();
        let active = admission.subscribe_active();
        let permit = admission.admit().expect("admit queued request");
        let key = RequestSerializationQueueKey::Global("test");
        let live_gate = gate();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let (blocked_tx, blocked_rx) = oneshot::channel::<()>();

        {
            let tx = tx.clone();
            queues
                .enqueue(
                    key.clone(),
                    RequestSerializationAccess::Exclusive,
                    QueuedInitializedRequest::new(Arc::clone(&live_gate), async move {
                        tx.send(FIRST_REQUEST_VALUE)
                            .expect("receiver should be open");
                        let _ = blocked_rx.await;
                    }),
                )
                .await;
        }
        {
            let tx = tx.clone();
            queues
                .enqueue(
                    key,
                    RequestSerializationAccess::Exclusive,
                    QueuedInitializedRequest::new(live_gate.clone(), async move {
                        let _permit = permit;
                        tx.send(SECOND_REQUEST_VALUE)
                            .expect("receiver should be open");
                    }),
                )
                .await;
        }
        drop(tx);

        assert_eq!(
            timeout(queue_drain_timeout(), rx.recv())
                .await
                .expect("timed out waiting for first request"),
            Some(FIRST_REQUEST_VALUE)
        );

        admission.begin_drain();
        assert_eq!(*active.borrow(), 1);
        live_gate.close().await;
        queues.discard_closed().await;
        assert_eq!(*active.borrow(), 0);

        let gate_for_shutdown = Arc::clone(&live_gate);
        let shutdown_task = tokio::spawn(async move {
            gate_for_shutdown.shutdown().await;
        });

        timeout(shutdown_wait_timeout(), shutdown_task)
            .await
            .expect_err("shutdown should wait for the running request");

        blocked_tx
            .send(())
            .expect("blocked request should still be waiting");

        assert_eq!(
            timeout(queue_drain_timeout(), rx.recv())
                .await
                .expect("timed out waiting for queue to drain"),
            None
        );
    }

    #[tokio::test]
    async fn same_key_shared_reads_run_concurrently() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("test");
        let (blocker_started_tx, blocker_started_rx) = oneshot::channel::<()>();
        let (blocker_release_tx, blocker_release_rx) = oneshot::channel::<()>();
        let (started_tx, mut started_rx) = mpsc::unbounded_channel();
        let (release_tx, _) = broadcast::channel::<()>(/*capacity*/ 1);

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    blocker_started_tx
                        .send(())
                        .expect("receiver should be open");
                    let _ = blocker_release_rx.await;
                }),
            )
            .await;
        timeout(queue_drain_timeout(), blocker_started_rx)
            .await
            .expect("blocker should start")
            .expect("sender should be open");

        for value in [FIRST_REQUEST_VALUE, SECOND_REQUEST_VALUE] {
            let started_tx = started_tx.clone();
            let mut release_rx = release_tx.subscribe();
            queues
                .enqueue(
                    key.clone(),
                    RequestSerializationAccess::SharedRead,
                    QueuedInitializedRequest::new(gate(), async move {
                        started_tx.send(value).expect("receiver should be open");
                        let _ = release_rx.recv().await;
                    }),
                )
                .await;
        }
        drop(started_tx);
        blocker_release_tx
            .send(())
            .expect("blocker should still be waiting");

        let mut started = Vec::new();
        for _ in 0..2 {
            started.push(
                timeout(queue_drain_timeout(), started_rx.recv())
                    .await
                    .expect("timed out waiting for shared read")
                    .expect("sender should be open"),
            );
        }
        assert_eq!(started, vec![FIRST_REQUEST_VALUE, SECOND_REQUEST_VALUE]);

        release_tx
            .send(())
            .expect("shared reads should still be waiting");
    }

    #[tokio::test]
    async fn later_shared_read_joins_running_shared_read() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("test");
        let (first_started_tx, first_started_rx) = oneshot::channel::<()>();
        let (first_release_tx, first_release_rx) = oneshot::channel::<()>();
        let (later_started_tx, later_started_rx) = oneshot::channel::<()>();

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::SharedRead,
                QueuedInitializedRequest::new(gate(), async move {
                    first_started_tx.send(()).expect("receiver should be open");
                    let _ = first_release_rx.await;
                }),
            )
            .await;
        timeout(queue_drain_timeout(), first_started_rx)
            .await
            .expect("first read should start")
            .expect("sender should be open");

        queues
            .enqueue(
                key,
                RequestSerializationAccess::SharedRead,
                QueuedInitializedRequest::new(gate(), async move {
                    later_started_tx.send(()).expect("receiver should be open");
                }),
            )
            .await;

        timeout(queue_drain_timeout(), later_started_rx)
            .await
            .expect("later read should join the running read")
            .expect("sender should be open");
        first_release_tx
            .send(())
            .expect("first read should still be waiting");
    }

    #[tokio::test]
    async fn later_shared_read_waits_behind_writer_queued_during_running_read() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("test");
        let (first_read_started_tx, first_read_started_rx) = oneshot::channel::<()>();
        let (first_read_release_tx, first_read_release_rx) = oneshot::channel::<()>();
        let (write_started_tx, write_started_rx) = oneshot::channel::<()>();
        let (write_release_tx, write_release_rx) = oneshot::channel::<()>();
        let (later_read_started_tx, later_read_started_rx) = oneshot::channel::<()>();

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::SharedRead,
                QueuedInitializedRequest::new(gate(), async move {
                    first_read_started_tx
                        .send(())
                        .expect("receiver should be open");
                    let _ = first_read_release_rx.await;
                }),
            )
            .await;
        timeout(queue_drain_timeout(), first_read_started_rx)
            .await
            .expect("first read should start")
            .expect("sender should be open");

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    write_started_tx.send(()).expect("receiver should be open");
                    let _ = write_release_rx.await;
                }),
            )
            .await;
        queues
            .enqueue(
                key,
                RequestSerializationAccess::SharedRead,
                QueuedInitializedRequest::new(gate(), async move {
                    later_read_started_tx
                        .send(())
                        .expect("receiver should be open");
                }),
            )
            .await;

        let mut write_started_rx = Box::pin(write_started_rx);
        timeout(shutdown_wait_timeout(), &mut write_started_rx)
            .await
            .expect_err("write should wait for the running read");
        let mut later_read_started_rx = Box::pin(later_read_started_rx);
        timeout(shutdown_wait_timeout(), &mut later_read_started_rx)
            .await
            .expect_err("later read should wait behind the queued write");

        first_read_release_tx
            .send(())
            .expect("first read should still be waiting");
        timeout(queue_drain_timeout(), &mut write_started_rx)
            .await
            .expect("write should start after the running read finishes")
            .expect("sender should be open");
        timeout(shutdown_wait_timeout(), &mut later_read_started_rx)
            .await
            .expect_err("later read should wait for the running write");

        write_release_tx
            .send(())
            .expect("write should still be waiting");
        timeout(queue_drain_timeout(), &mut later_read_started_rx)
            .await
            .expect("later read should start after the write finishes")
            .expect("sender should be open");
    }

    #[tokio::test]
    async fn startup_config_reads_run_concurrently_and_exclude_writes() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("config");
        let (blocker_started_tx, blocker_started_rx) = oneshot::channel::<()>();
        let (blocker_release_tx, blocker_release_rx) = oneshot::channel::<()>();
        let (read_started_tx, mut read_started_rx) = mpsc::unbounded_channel();
        let (read_release_tx, _) = broadcast::channel::<()>(/*capacity*/ 1);
        let (write_started_tx, write_started_rx) = oneshot::channel::<()>();

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    blocker_started_tx
                        .send(())
                        .expect("receiver should be open");
                    let _ = blocker_release_rx.await;
                }),
            )
            .await;
        timeout(queue_drain_timeout(), blocker_started_rx)
            .await
            .expect("blocker should start")
            .expect("sender should be open");

        for (value, request) in [
            (
                FIRST_REQUEST_VALUE,
                ClientRequest::HooksList {
                    request_id: RequestId::Integer(i64::from(FIRST_REQUEST_VALUE)),
                    params: HooksListParams::default(),
                },
            ),
            (
                SECOND_REQUEST_VALUE,
                ClientRequest::ConfigRequirementsRead {
                    request_id: RequestId::Integer(i64::from(SECOND_REQUEST_VALUE)),
                    params: None,
                },
            ),
        ] {
            let read_started_tx = read_started_tx.clone();
            let mut read_release_rx = read_release_tx.subscribe();
            let (request_key, access) = RequestSerializationQueueKey::from_scope(
                ConnectionId(0),
                request
                    .serialization_scope()
                    .expect("startup config reads should be serialized"),
            );
            queues
                .enqueue(
                    request_key,
                    access,
                    QueuedInitializedRequest::new(gate(), async move {
                        read_started_tx
                            .send(value)
                            .expect("receiver should be open");
                        let _ = read_release_rx.recv().await;
                    }),
                )
                .await;
        }

        let config_write = ClientRequest::ConfigBatchWrite {
            request_id: RequestId::Integer(i64::from(THIRD_REQUEST_VALUE)),
            params: ConfigBatchWriteParams {
                edits: Vec::new(),
                file_path: None,
                expected_version: None,
                reload_user_config: false,
            },
        };
        let (write_key, write_access) = RequestSerializationQueueKey::from_scope(
            ConnectionId(0),
            config_write
                .serialization_scope()
                .expect("config writes should be serialized"),
        );
        queues
            .enqueue(
                write_key,
                write_access,
                QueuedInitializedRequest::new(gate(), async move {
                    write_started_tx.send(()).expect("receiver should be open");
                }),
            )
            .await;
        drop(read_started_tx);
        blocker_release_tx
            .send(())
            .expect("blocker should still be waiting");

        for _ in 0..2 {
            timeout(queue_drain_timeout(), read_started_rx.recv())
                .await
                .expect("timed out waiting for shared read")
                .expect("sender should be open");
        }
        let mut write_started_rx = Box::pin(write_started_rx);
        timeout(shutdown_wait_timeout(), &mut write_started_rx)
            .await
            .expect_err("write should wait for running shared reads");

        read_release_tx
            .send(())
            .expect("shared reads should still be waiting");
        timeout(queue_drain_timeout(), &mut write_started_rx)
            .await
            .expect("write should start after shared reads finish")
            .expect("sender should be open");
    }

    #[tokio::test]
    async fn later_shared_reads_do_not_jump_ahead_of_queued_write() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Global("test");
        let (blocker_started_tx, blocker_started_rx) = oneshot::channel::<()>();
        let (blocker_release_tx, blocker_release_rx) = oneshot::channel::<()>();
        let (first_read_started_tx, first_read_started_rx) = oneshot::channel::<()>();
        let (first_read_release_tx, first_read_release_rx) = oneshot::channel::<()>();
        let (write_started_tx, write_started_rx) = oneshot::channel::<()>();
        let (write_release_tx, write_release_rx) = oneshot::channel::<()>();
        let (later_read_started_tx, later_read_started_rx) = oneshot::channel::<()>();

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    blocker_started_tx
                        .send(())
                        .expect("receiver should be open");
                    let _ = blocker_release_rx.await;
                }),
            )
            .await;
        timeout(queue_drain_timeout(), blocker_started_rx)
            .await
            .expect("blocker should start")
            .expect("sender should be open");

        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::SharedRead,
                QueuedInitializedRequest::new(gate(), async move {
                    first_read_started_tx
                        .send(())
                        .expect("receiver should be open");
                    let _ = first_read_release_rx.await;
                }),
            )
            .await;
        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::Exclusive,
                QueuedInitializedRequest::new(gate(), async move {
                    write_started_tx.send(()).expect("receiver should be open");
                    let _ = write_release_rx.await;
                }),
            )
            .await;
        queues
            .enqueue(
                key.clone(),
                RequestSerializationAccess::SharedRead,
                QueuedInitializedRequest::new(gate(), async move {
                    later_read_started_tx
                        .send(())
                        .expect("receiver should be open");
                }),
            )
            .await;
        blocker_release_tx
            .send(())
            .expect("blocker should still be waiting");

        timeout(queue_drain_timeout(), first_read_started_rx)
            .await
            .expect("first read should start")
            .expect("sender should be open");
        let mut write_started_rx = Box::pin(write_started_rx);
        timeout(shutdown_wait_timeout(), &mut write_started_rx)
            .await
            .expect_err("write should wait for the first read");
        let mut later_read_started_rx = Box::pin(later_read_started_rx);
        timeout(shutdown_wait_timeout(), &mut later_read_started_rx)
            .await
            .expect_err("later read should wait behind the queued write");

        first_read_release_tx
            .send(())
            .expect("first read should still be waiting");
        timeout(queue_drain_timeout(), &mut write_started_rx)
            .await
            .expect("write should start after the first read")
            .expect("sender should be open");
        timeout(shutdown_wait_timeout(), &mut later_read_started_rx)
            .await
            .expect_err("later read should still wait while the write is running");

        write_release_tx
            .send(())
            .expect("write should still be waiting");
        timeout(queue_drain_timeout(), &mut later_read_started_rx)
            .await
            .expect("later read should start after the write")
            .expect("sender should be open");
    }
}

#[cfg(test)]
mod hydration_tests {
    use super::*;
    use tokio::sync::oneshot;
    use tokio::time::Duration;
    use tokio::time::timeout;

    #[tokio::test]
    async fn full_read_admits_only_metadata_and_joins_it_before_advancing() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Thread {
            thread_id: "example".into(),
        };
        let exclusive = RequestSerializationAccess::Exclusive;
        let (events, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let (release_load, load) = oneshot::channel::<()>();
        let (release_metadata, metadata) = oneshot::channel::<()>();
        let (release_write, write) = oneshot::channel::<()>();
        for (index, (kind, wait)) in [
            (ThreadLoad::FullRead, Some(load)),
            (ThreadLoad::FullRead, None),
            (ThreadLoad::Metadata, Some(metadata)),
            (ThreadLoad::Other, Some(write)),
            (ThreadLoad::Metadata, None),
        ]
        .into_iter()
        .enumerate()
        {
            let tx = events.clone();
            let mut request =
                QueuedInitializedRequest::new(Arc::new(ConnectionRpcGate::new()), async move {
                    tx.send(index).unwrap();
                    if let Some(wait) = wait {
                        wait.await.unwrap();
                        tx.send(index + 10).unwrap();
                    }
                });
            request.thread_load = kind;
            queues.enqueue(key.clone(), exclusive, request).await;
        }
        timeout(Duration::from_secs(5), async {
            assert_eq!(rx.recv().await, Some(0));
            assert_eq!(rx.recv().await, Some(2));
            release_load.send(()).unwrap();
            assert_eq!(rx.recv().await, Some(10));
            release_metadata.send(()).unwrap();
            assert_eq!(rx.recv().await, Some(12));
            assert_eq!(rx.recv().await, Some(1));
            assert_eq!(rx.recv().await, Some(3));
            release_write.send(()).unwrap();
            assert_eq!(rx.recv().await, Some(13));
            assert_eq!(rx.recv().await, Some(4));
        })
        .await
        .expect("thread queue stalled");
    }

    #[tokio::test]
    async fn full_read_cannot_skip_a_resume() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Thread {
            thread_id: "example".into(),
        };
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let (release, wait) = oneshot::channel::<()>();
        let mut wait = Some(wait);
        for (index, kind) in [
            ThreadLoad::FullRead,
            ThreadLoad::Metadata,
            ThreadLoad::FullResume(
                Arc::new(ThreadResumeParams::default()),
                CancellationToken::new(),
            ),
            ThreadLoad::Metadata,
        ]
        .into_iter()
        .enumerate()
        {
            let tx = tx.clone();
            let block = wait.take();
            let mut request = QueuedInitializedRequest::new_background(async move {
                tx.send(index).unwrap();
                if let Some(block) = block {
                    block.await.unwrap();
                    tx.send(4).unwrap();
                }
            });
            request.thread_load = kind;
            queues
                .enqueue(key.clone(), RequestSerializationAccess::Exclusive, request)
                .await;
        }
        timeout(Duration::from_secs(5), async {
            assert_eq!(rx.recv().await, Some(0));
            assert_eq!(rx.recv().await, Some(1));
            release.send(()).unwrap();
            for index in [4, 2, 3] {
                assert_eq!(rx.recv().await, Some(index));
            }
        })
        .await
        .expect("resume barrier stalled");
    }

    #[tokio::test]
    async fn warm_resume_allows_metadata_but_preserves_barriers() {
        let queues = RequestSerializationQueues::default();
        let key = RequestSerializationQueueKey::Thread {
            thread_id: "example".into(),
        };
        let exclusive = RequestSerializationAccess::Exclusive;
        let params = Arc::new(ThreadResumeParams::default());
        let disconnect = CancellationToken::new();
        let (entered, ready) = oneshot::channel();
        let mut first = QueuedInitializedRequest::new_background(async move {
            let result = hydrate_running_thread(async move {
                entered.send(()).unwrap();
                std::future::pending::<()>().await
            })
            .await;
            assert!(result.is_none());
        });
        first.thread_load = ThreadLoad::FullResume(params.clone(), disconnect.clone());
        queues.enqueue(key.clone(), exclusive, first).await;
        ready.await.unwrap();
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        for (index, kind) in [
            ThreadLoad::FullResume(params, CancellationToken::new()),
            ThreadLoad::Metadata,
            ThreadLoad::Other,
            ThreadLoad::Metadata,
        ]
        .into_iter()
        .enumerate()
        {
            let tx = tx.clone();
            let mut request = QueuedInitializedRequest::new_background(async move {
                tx.send(index).unwrap();
            });
            request.thread_load = kind;
            queues.enqueue(key.clone(), exclusive, request).await;
        }
        assert_eq!(
            timeout(Duration::from_secs(5), rx.recv()).await.unwrap(),
            Some(1)
        );
        disconnect.cancel();
        for index in [0, 2, 3] {
            assert_eq!(
                timeout(Duration::from_secs(5), rx.recv()).await.unwrap(),
                Some(index)
            );
        }
    }
}
