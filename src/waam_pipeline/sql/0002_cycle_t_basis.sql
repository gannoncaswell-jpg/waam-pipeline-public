


ALTER TABLE cycles ADD COLUMN t_basis text CHECK (t_basis IN ('stage2-hold', 'read-temp'));
