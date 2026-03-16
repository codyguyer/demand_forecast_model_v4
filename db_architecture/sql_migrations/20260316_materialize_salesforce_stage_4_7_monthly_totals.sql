IF OBJECT_ID(N'dbo.fact_salesforce_monthly_totals_stage_4_7', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_salesforce_monthly_totals_stage_4_7 (
        month_value DATE NOT NULL,
        group_key NVARCHAR(100) NOT NULL,
        bu_code NVARCHAR(20) NOT NULL,
        sum_quantity DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_quantity DEFAULT ((0)),
        sum_total_price DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_total_price DEFAULT ((0)),
        sum_factored_revenue DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_factored_revenue DEFAULT ((0)),
        sum_factored_quantity DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_factored_quantity DEFAULT ((0)),
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_salesforce_monthly_totals_stage_4_7 PRIMARY KEY (month_value, group_key, bu_code)
    );
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_salesforce_monthly_totals_stage_4_7')
      AND name = N'IX_fact_sf_stage_4_7_bu_month'
)
BEGIN
    CREATE INDEX IX_fact_sf_stage_4_7_bu_month
        ON dbo.fact_salesforce_monthly_totals_stage_4_7 (bu_code, month_value);
END
GO

CREATE OR ALTER VIEW dbo.vw_salesforce_monthly_totals_stage_4_7
AS
SELECT
    month_value AS [Month],
    group_key,
    bu_code AS BU,
    sum_quantity AS Sum_Quantity,
    sum_total_price AS Sum_Total_Price,
    sum_factored_revenue AS Sum_Factored_Revenue,
    sum_factored_quantity AS Sum_Factored_Quantity
FROM dbo.fact_salesforce_monthly_totals_stage_4_7;
GO
