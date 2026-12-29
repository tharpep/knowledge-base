CREATE TABLE IF NOT EXISTS note_passages (
    path        TEXT NOT NULL,
    piece       INTEGER NOT NULL,
    mark        TEXT NOT NULL,
    head        TEXT NOT NULL,
    body        TEXT NOT NULL,
    from_page   BOOLEAN NOT NULL,
    embedding   vector(1024) NOT NULL,
    PRIMARY KEY (path, piece)
);
