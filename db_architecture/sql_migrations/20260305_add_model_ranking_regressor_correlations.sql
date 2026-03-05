IF COL_LENGTH('dbo.fact_model_rankings', 'regressor_corr_pearson') IS NULL
BEGIN
    ALTER TABLE dbo.fact_model_rankings
    ADD regressor_corr_pearson DECIMAL(28,10) NULL;
END
GO

IF COL_LENGTH('dbo.fact_model_rankings', 'regressor_corr_spearman') IS NULL
BEGIN
    ALTER TABLE dbo.fact_model_rankings
    ADD regressor_corr_spearman DECIMAL(28,10) NULL;
END
GO
