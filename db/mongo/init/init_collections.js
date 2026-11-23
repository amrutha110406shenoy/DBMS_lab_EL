// ChronoLedger MongoDB setup: runs once, on first start, via /docker-entrypoint-initdb.d.
// Collections hold high-frequency, variable-schema data (F5, F6). Shared keys with
// PostgreSQL: emp_id, task_id, entry_id. All documents carry an integer emp_id.
const app = db.getSiblingDB('chronoledger');

app.createUser({
  user: 'chrono_app',
  pwd: process.env.MONGO_APP_PASSWORD,
  roles: [{ role: 'readWrite', db: 'chronoledger' }],  // least privilege: this db only
});

const RETENTION_SECONDS = 365 * 24 * 3600;  // §5.1 raw-event retention (reviewed annually)

// F5: start / stop / heartbeat pings. _id is a client-generated UUID so retries are idempotent.
app.createCollection('timer_pings', {
  validator: { $jsonSchema: {
    bsonType: 'object',
    required: ['emp_id', 'task_id', 'kind', 'ts'],
    properties: {
      emp_id:  { bsonType: 'int' },
      task_id: { bsonType: 'int' },
      kind:    { enum: ['start', 'heartbeat', 'stop'] },
      ts:      { bsonType: 'date' },
    },
  } },
});
app.timer_pings.createIndex({ emp_id: 1, ts: 1 });
app.timer_pings.createIndex({ ts: 1 }, { expireAfterSeconds: RETENTION_SECONDS });

// F5: raw UI/activity events; payload shape varies by type.
app.createCollection('activity_events', {
  validator: { $jsonSchema: {
    bsonType: 'object',
    required: ['emp_id', 'type', 'ts'],
    properties: {
      emp_id:   { bsonType: 'int' },
      type:     { bsonType: 'string' },
      ts:       { bsonType: 'date' },
      entry_id: { bsonType: ['long', 'int'] },
      task_id:  { bsonType: 'int' },
    },
  } },
});
app.activity_events.createIndex({ emp_id: 1, ts: 1 });
app.activity_events.createIndex({ entry_id: 1 }, { sparse: true });
app.activity_events.createIndex({ ts: 1 }, { expireAfterSeconds: RETENTION_SECONDS });

// F6: one document per edit of a timesheet entry (old and new values). Never updated.
app.createCollection('edit_history', {
  validator: { $jsonSchema: {
    bsonType: 'object',
    required: ['entry_id', 'emp_id', 'edited_by', 'old', 'new', 'ts'],
    properties: {
      entry_id:  { bsonType: ['long', 'int'] },
      emp_id:    { bsonType: 'int' },
      edited_by: { bsonType: 'int' },
      old:       { bsonType: 'object' },
      new:       { bsonType: 'object' },
      ts:        { bsonType: 'date' },
    },
  } },
});
app.edit_history.createIndex({ entry_id: 1, ts: 1 });
app.edit_history.createIndex({ emp_id: 1, ts: 1 });

// F6: comments on a task or an entry. Edits keep prior versions; deletes are soft (§5.1).
app.createCollection('task_comments', {
  validator: { $jsonSchema: {
    bsonType: 'object',
    required: ['task_id', 'emp_id', 'body', 'created_at', 'deleted'],
    properties: {
      task_id:    { bsonType: 'int' },
      entry_id:   { bsonType: ['long', 'int', 'null'] },
      emp_id:     { bsonType: 'int' },
      body:       { bsonType: 'string', maxLength: 4000 },
      versions:   { bsonType: 'array' },
      deleted:    { bsonType: 'bool' },
      created_at: { bsonType: 'date' },
    },
  } },
});
app.task_comments.createIndex({ task_id: 1, created_at: -1 });
app.task_comments.createIndex({ entry_id: 1 }, { sparse: true });
app.task_comments.createIndex({ emp_id: 1 });
