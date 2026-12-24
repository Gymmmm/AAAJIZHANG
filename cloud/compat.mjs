export const schema = [
  "CREATE TABLE IF NOT EXISTS ledger_options(chat INTEGER PRIMARY KEY, in_limit INTEGER DEFAULT 5,out_limit INTEGER DEFAULT 5,mode TEXT DEFAULT 'double',display TEXT DEFAULT 'note',currency TEXT DEFAULT 'CNY',pinned INTEGER DEFAULT 0,classification INTEGER DEFAULT 0,address TEXT DEFAULT '',group_name TEXT DEFAULT '',market INTEGER DEFAULT 0);",
  "CREATE TABLE IF NOT EXISTS ledger_members(chat INTEGER,uid INTEGER,name TEXT,username TEXT,PRIMARY KEY(chat,uid));",
  "CREATE TABLE IF NOT EXISTS ledger_person(chat INTEGER,uid INTEGER,rate INTEGER,fee INTEGER,PRIMARY KEY(chat,uid));",
  "CREATE TABLE IF NOT EXISTS ledger_global_staff(uid INTEGER PRIMARY KEY);",
  "CREATE TABLE IF NOT EXISTS ledger_entry_meta(chat INTEGER,msg INTEGER,subject INTEGER,name TEXT,actor TEXT,team TEXT DEFAULT '',receipt INTEGER,PRIMARY KEY(chat,msg));",
  "CREATE TABLE IF NOT EXISTS ledger_teams(chat INTEGER,name TEXT,PRIMARY KEY(chat,name));",
  "CREATE TABLE IF NOT EXISTS ledger_team_members(chat INTEGER,uid INTEGER,team TEXT,PRIMARY KEY(chat,uid));",
  "CREATE TABLE IF NOT EXISTS ledger_confirmation(chat INTEGER,uid INTEGER,action TEXT,expires INTEGER,PRIMARY KEY(chat,uid));",
  "CREATE TABLE IF NOT EXISTS ledger_live_rate(chat INTEGER PRIMARY KEY,source TEXT NOT NULL);"
];
