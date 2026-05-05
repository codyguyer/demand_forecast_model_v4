/*
    Migration: Product Transition Map + Audit
    Date:      2026-04-06
    Purpose:   Track legacy→new product relationships for training data blending
               and automatic cutover detection.

    Tables created:
      - dbo.product_transition_map   (mapping + status)
      - dbo.product_transition_audit (per-run evaluation log)
*/

-- ============================================================
-- 1. product_transition_map
-- ============================================================
IF OBJECT_ID(N'dbo.product_transition_map', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.product_transition_map (
        transition_id          INT            IDENTITY(1,1) NOT NULL,
        legacy_product_code    NVARCHAR(50)   NOT NULL,
        legacy_bu_code         NVARCHAR(10)   NOT NULL,
        new_product_code       NVARCHAR(50)   NOT NULL,
        new_bu_code            NVARCHAR(10)   NOT NULL,
        relationship_type      NVARCHAR(20)   NOT NULL,
        blend_weight           DECIMAL(5,4)   NOT NULL
            CONSTRAINT DF_ptm_blend_weight DEFAULT (1.0),
        blend_start_date       DATE           NULL,
        transition_status      NVARCHAR(20)   NOT NULL
            CONSTRAINT DF_ptm_status DEFAULT (N'blending'),
        graduated_at_utc       DATETIME2(0)   NULL,
        graduated_reason       NVARCHAR(200)  NULL,
        notes                  NVARCHAR(500)  NULL,
        created_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_ptm_created DEFAULT (SYSUTCDATETIME()),
        updated_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_ptm_updated DEFAULT (SYSUTCDATETIME()),

        CONSTRAINT PK_product_transition_map
            PRIMARY KEY CLUSTERED (transition_id),

        CONSTRAINT UQ_product_transition
            UNIQUE (legacy_product_code, legacy_bu_code,
                    new_product_code, new_bu_code),

        CONSTRAINT CK_ptm_relationship_type
            CHECK (relationship_type IN (N'replacement', N'partial_overlap', N'related')),

        CONSTRAINT CK_ptm_transition_status
            CHECK (transition_status IN (N'blending', N'graduated', N'manual_hold')),

        CONSTRAINT CK_ptm_blend_weight_range
            CHECK (blend_weight > 0.0 AND blend_weight <= 1.0)
    );

    CREATE NONCLUSTERED INDEX IX_ptm_new_product
        ON dbo.product_transition_map (new_product_code, new_bu_code, transition_status);

    CREATE NONCLUSTERED INDEX IX_ptm_legacy_product
        ON dbo.product_transition_map (legacy_product_code, legacy_bu_code);

    PRINT 'Created table dbo.product_transition_map';
END
ELSE
    PRINT 'Table dbo.product_transition_map already exists — skipped.';
GO


-- ============================================================
-- 2. product_transition_audit
-- ============================================================
IF OBJECT_ID(N'dbo.product_transition_audit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.product_transition_audit (
        audit_id               BIGINT         IDENTITY(1,1) NOT NULL,
        transition_id          INT            NOT NULL,
        run_id                 NVARCHAR(50)   NOT NULL,
        evaluation_date        DATE           NOT NULL,
        own_history_months     INT            NOT NULL,
        own_nonzero_months     INT            NOT NULL,
        own_cv                 DECIMAL(10,4)  NULL,
        blended_mae            DECIMAL(28,10) NULL,
        own_only_mae           DECIMAL(28,10) NULL,
        decision               NVARCHAR(20)   NOT NULL,
        decision_reason        NVARCHAR(500)  NULL,
        created_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_pta_created DEFAULT (SYSUTCDATETIME()),

        CONSTRAINT PK_product_transition_audit
            PRIMARY KEY CLUSTERED (audit_id),

        CONSTRAINT FK_pta_transition_id
            FOREIGN KEY (transition_id)
            REFERENCES dbo.product_transition_map (transition_id),

        CONSTRAINT CK_pta_decision
            CHECK (decision IN (N'keep_blending', N'graduate', N'insufficient_data'))
    );

    CREATE NONCLUSTERED INDEX IX_pta_run_id
        ON dbo.product_transition_audit (run_id);

    CREATE NONCLUSTERED INDEX IX_pta_transition_run
        ON dbo.product_transition_audit (transition_id, run_id);

    PRINT 'Created table dbo.product_transition_audit';
END
ELSE
    PRINT 'Table dbo.product_transition_audit already exists — skipped.';
GO
